import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from freight_agent.billing import OUTPUT_FIELDS
from freight_agent.demo import SAMPLE_DIR
from freight_agent.documents import OcrError
from freight_agent.extraction import DeepSeekExtractor, ExtractionError, validate_evidence
from freight_agent.main import TemporaryOcrFiles, create_app
from freight_agent.models import ChargeCandidate, Evidence, SourceBlock
from freight_agent.settings import Settings


def _demo_request(client: TestClient, existing: bytes | None = None):
    request = {"file": ("amendment.eml", (SAMPLE_DIR / "amendment.eml").read_bytes(), "message/rfc822")}
    if existing is not None:
        request["existing_bills"] = ("existing.json", existing, "application/json")
    return client.post("/api/process", files=request)


def _existing_bytes() -> bytes:
    return (SAMPLE_DIR / "existing_bills.json").read_bytes()


def test_demo_update_and_replay_through_upload_api():
    with TestClient(create_app(Settings())) as client:
        assert client.get("/").status_code == 200
        assert client.get("/static/app.js").status_code == 200
        old_bills = client.get("/samples/existing_bills.json").content
        response = _demo_request(client, old_bills)
        assert response.status_code == 200
        assert response.headers["X-Freight-Mode"] == "demo"
        bill, = response.json()
        assert set(bill) == {
            "operation", "document_info", "transaction_party", "charge_details", "financial_attributes", "audit_trail",
        }
        assert bill["operation"] == "UPDATE"
        assert bill["document_info"] == {
            "document_type": "Debit Note", "reference_no": "DN-202609-001", "document_date": "2026-09-20",
        }
        assert bill["transaction_party"] == {"issuer": "Destination Agent", "recipient": "Origin Agent"}
        assert bill["charge_details"] == {
            "charge_item": "Handling Charge", "amount": 40, "currency": "USD", "payment_term": "PP",
        }
        assert bill["financial_attributes"] == {"accounting_entity": "Origin Agent", "posting_type": "AP"}
        assert set(bill["audit_trail"]) == {"ai_reasoning"}
        assert "原文证据 amendment.eml · 邮件正文\n请将 DN-202609-001 的 Handling Fee 由 USD 35 调整为 USD 40。" in bill["audit_trail"]["ai_reasoning"]
        replay, = _demo_request(client, response.content).json()
        assert replay["operation"] == "NO_CHANGE"


@pytest.mark.parametrize("existing", [None, json.dumps(json.loads(_existing_bytes()) * 2).encode()])
def test_amendment_without_unique_original_goes_to_review(existing):
    with TestClient(create_app(Settings())) as client:
        result, = _demo_request(client, existing).json()
    assert result["operation"] == "PENDING_REVIEW"


def _ocr(filename: str, _contents: bytes) -> list[SourceBlock]:
    return [SourceBlock(
        source=filename, location="第 1 页",
        text=(
            "Invoice INV-01\nDocument date: 20 September 2026\n"
            "Issuer: Destination Agent\nBill To: Origin Agent\n"
            "Doc Fee USD 15.20.\nQuantity: 1; Unit price: USD 15.20.\n"
            "Subtotal: USD 15.20.\nSales tax: USD 0.80.\nGrand total: USD 16.00.\n"
            "Payment Term: PP (Prepaid). Origin Agent pays Destination Agent\n"
        ),
    )]


def _extract(sources: list[SourceBlock], amount: str = "15.20") -> list[ChargeCandidate]:
    source, = sources
    quotes = {
        "document_type": "Invoice INV-01", "reference_no": "Invoice INV-01",
        "document_date": "Document date: 20 September 2026",
        "issuer": "Issuer: Destination Agent", "recipient": "Bill To: Origin Agent",
        "charge_item": "Doc Fee USD 15.20.", "currency": "Doc Fee USD 15.20.", "amount": "Doc Fee USD 15.20.",
        "quantity": "Quantity: 1", "unit_price": "Unit price: USD 15.20.",
        "subtotal": "Subtotal: USD 15.20.", "tax": "Sales tax: USD 0.80.",
        "total": "Grand total: USD 16.00.", "payment_term": "Payment Term: PP (Prepaid).",
        "payer": "Origin Agent pays Destination Agent", "payee": "Origin Agent pays Destination Agent",
    }
    candidate = ChargeCandidate(
        document_type="Invoice", reference_no="INV-01", document_date="2026-09-20",
        issuer="Destination Agent", recipient="Origin Agent", charge_item="Doc Fee", amount=amount,
        currency="USD", payment_term="PP (Prepaid)", quantity="1", unit_price="15.20", subtotal="15.20",
        tax="0.80", total="16.00", payer="Origin Agent", payee="Destination Agent",
        evidence=[Evidence(field=field, source=source.source, quote=quote) for field, quote in quotes.items()],
    )
    return [candidate, candidate]


@pytest.mark.parametrize("entity,expected", [("Origin Agent", "AP"), ("Destination Agent", "AR")])
def test_create_deduplicates_and_uses_configured_accounting_perspective(entity, expected):
    app = create_app(Settings(accounting_entity=entity), extractor=_extract, ocr=_ocr)
    with TestClient(app) as client:
        response = client.post("/api/process", files={"file": ("invoice.pdf", b"%PDF-1.4")})
    assert response.status_code == 200
    bill, = response.json()
    assert bill["operation"] == "CREATE"
    assert bill["document_info"] == {
        "document_type": "Invoice", "reference_no": "INV-01", "document_date": "2026-09-20",
    }
    assert bill["transaction_party"] == {"issuer": "Destination Agent", "recipient": "Origin Agent"}
    assert bill["charge_details"] == {
        "charge_item": "Documentation Fee", "amount": 15.20, "currency": "USD", "payment_term": "PP",
    }
    assert bill["financial_attributes"]["posting_type"] == expected


def test_model_amount_without_matching_evidence_goes_to_review():
    app = create_app(Settings(accounting_entity="Origin Agent"), extractor=lambda s: _extract(s, "99"), ocr=_ocr)
    with TestClient(app) as client:
        response = client.post("/api/process", files={"file": ("invoice.pdf", b"%PDF-1.4")})
    bill, = response.json()
    assert bill["operation"] == "PENDING_REVIEW"
    assert bill["charge_details"]["amount"] is None
    assert any("amount" in reason for reason in bill["audit_trail"]["ai_reasoning"])


def test_model_cannot_use_a_fee_amount_as_the_document_reference():
    def extract(sources):
        candidate = _extract(sources)[0]
        evidence = [item for item in candidate.evidence if item.field != "reference_no"]
        evidence.append(Evidence(field="reference_no", source=sources[0].source, quote="Doc Fee USD 15.20."))
        return [candidate.model_copy(update={"reference_no": "15.20", "evidence": evidence})]

    app = create_app(Settings(accounting_entity="Origin Agent"), extractor=extract, ocr=_ocr)
    with TestClient(app) as client:
        response = client.post("/api/process", files={"file": ("invoice.pdf", b"%PDF-1.4")})

    assert response.status_code == 200
    bill, = response.json()
    assert bill["operation"] == "PENDING_REVIEW"
    assert bill["document_info"]["reference_no"] is None
    assert bill["charge_details"]["amount"] == 15.20
    assert any("reference_no" in reason for reason in bill["audit_trail"]["ai_reasoning"])


@pytest.mark.parametrize("reference,fee,expected", [
    ("INV-01", "Doc Fee", "UPDATE"),
    ("INV-02", "Doc Fee", "PENDING_REVIEW"),
    ("INV-01", "Handling Fee", "PENDING_REVIEW"),
])
def test_amendment_quote_uses_the_invoice_and_fee_named_in_the_original_line(reference, fee, expected):
    quote = "由 USD 15.20 调整为 USD 20"

    def ocr(filename, contents):
        block, = _ocr(filename, contents)
        return [block.model_copy(update={"text": f"{block.text}\n请将 {reference} 的 {fee} {quote}。"})]

    def extract(sources):
        candidate = _extract(sources)[0]
        change = Evidence(field="changes.amount", source=sources[0].source, quote=quote)
        return [candidate.model_copy(update={"changes": {"amount": "20"}, "evidence": [*candidate.evidence, change]})]

    originals = [{"reference_no": "INV-01", "charge_item": "Doc Fee", "amount": 15.20,
                  "currency": "USD", "payment_term": "PP"}]
    with TestClient(create_app(Settings(accounting_entity="Origin Agent"), extractor=extract, ocr=ocr)) as client:
        response = client.post("/api/process", files={"file": ("invoice.pdf", b"%PDF-1.4"),
                                                     "existing_bills": ("ledger.json", json.dumps(originals))})

    assert response.status_code == 200
    bill, = response.json()
    assert bill["operation"] == expected
    assert bill["charge_details"]["amount"] == (20 if expected == "UPDATE" else 15.20)


@pytest.mark.parametrize("amount,expected_operation,expected_amount", [
    ("2", "PENDING_REVIEW", None), ("20", "PENDING_REVIEW", None), ("40", "CREATE", 40),
])
def test_amount_quote_has_to_support_the_amount_role(amount, expected_operation, expected_amount):
    row = "Handling Fee | Qty 2 | Unit USD 20 | Line Total USD 40"

    def ocr(filename, _contents):
        return [SourceBlock(source=filename, text=f"{row}\nOrigin Agent pays Destination Agent")]

    def extract(sources):
        return [ChargeCandidate(
            charge_item="Handling Fee", amount=amount, currency="USD",
            payer="Origin Agent", payee="Destination Agent",
            evidence=[Evidence(field=field, source=sources[0].source, quote=quote) for field, quote in (
                ("charge_item", row), ("amount", row), ("currency", row),
                ("payer", "Origin Agent pays Destination Agent"), ("payee", "Origin Agent pays Destination Agent"),
            )],
        )]

    with TestClient(create_app(Settings(accounting_entity="Origin Agent"), extractor=extract, ocr=ocr)) as client:
        response = client.post("/api/process", files={"file": ("bill.pdf", b"%PDF-1.4")})
    bill, = response.json()
    assert bill["operation"] == expected_operation
    assert bill["charge_details"]["amount"] == expected_amount


@pytest.mark.parametrize("quote,amount,accepted", [
    ("40.00", "40.00", True),
    ("20.00", "20.00", False),
    ("Doc Fee  1  70.00  70.00", "70.00", False),
])
def test_numeric_evidence_uses_original_row_and_column(quote, amount, accepted):
    source = SourceBlock(source="bill.pdf", text=(
        "Description  Qty  Rate  Amount\nHandling Fee  2  20.00  40.00\nDoc Fee  1  70.00  70.00"
    ))
    candidate = ChargeCandidate(charge_item="Handling Fee", amount=amount, evidence=[
        Evidence(field="charge_item", source=source.source, quote="Handling Fee"),
        Evidence(field="amount", source=source.source, quote=quote),
    ])
    validated, = validate_evidence([candidate], [source])
    assert validated.amount == (amount if accepted else None)


def test_gateway_amount_evidence_cannot_use_another_fee_row():
    text = json.dumps({"chargeList": [
        {"chargeItem": "Handling Fee", "amount": "40.00"},
        {"chargeItem": "Doc Fee", "amount": "20.00"},
    ]}, separators=(",", ":"))
    source = SourceBlock(source="bill.pdf", text=text)
    for amount, expected in [("40.00", "40.00"), ("20.00", None)]:
        candidate = ChargeCandidate(charge_item="Handling Fee", amount=amount, evidence=[
            Evidence(field="charge_item", source=source.source, quote="Handling Fee"),
            Evidence(field="amount", source=source.source, quote=text),
        ])
        validated, = validate_evidence([candidate], [source])
        assert validated.amount == expected


def test_amount_quote_does_not_match_only_the_prefix_of_another_fee_name():
    quote = "WHARFAGE ADMINISTRATION FEE USD 5.00"
    source = SourceBlock(source="bill.pdf", text=quote)
    validated, = validate_evidence([ChargeCandidate(charge_item="WHARFAGE", amount="5.00", evidence=[
        Evidence(field="charge_item", source=source.source, quote="WHARFAGE"),
        Evidence(field="amount", source=source.source, quote=quote),
    ])], [source])
    assert validated.amount is None


def test_total_evidence_keeps_compact_currency_and_original_quote():
    quote = "TOTAL CHARGES TO BE PAID: 245.0000USD"
    source = SourceBlock(source="bill.pdf", text=quote)
    validated, = validate_evidence([ChargeCandidate(total="245.00", currency="USD", evidence=[
        Evidence(field="total", source=source.source, quote=quote),
        Evidence(field="currency", source=source.source, quote=quote),
    ])], [source])
    assert validated.total == "245.00"
    assert validated.currency == "USD"
    assert [item.quote for item in validated.evidence] == [quote, quote]


@pytest.mark.parametrize("statement", [
    "Origin Agent pays Destination Agent", "由 Origin Agent 向 Destination Agent 付款", "SHA pay TAR: H/C $50",
])
def test_payment_roles_keep_direction_outside_model_assignment(statement):
    payer, payee = ("SHA", "TAR") if statement.startswith("SHA") else ("Origin Agent", "Destination Agent")
    source = SourceBlock(source="mail.eml", text=statement)
    evidence = [Evidence(field=role, source=source.source, quote=statement) for role in ("payer", "payee")]
    normal, reversed_roles = validate_evidence([
        ChargeCandidate(payer=payer, payee=payee, evidence=evidence),
        ChargeCandidate(payer=payee, payee=payer, evidence=evidence),
    ], [source])
    assert (normal.payer, normal.payee) == (payer, payee)
    assert not normal.review_reasons
    assert (reversed_roles.payer, reversed_roles.payee) == (None, None)
    assert reversed_roles.review_reasons


def test_wrong_payment_roles_prevent_creating_reversed_ar_invoice():
    def reversed_extract(sources):
        return [candidate.model_copy(update={"payer": candidate.payee, "payee": candidate.payer})
                for candidate in _extract(sources)]

    app = create_app(Settings(accounting_entity="Origin Agent"), extractor=reversed_extract, ocr=_ocr)
    with TestClient(app) as client:
        response = client.post("/api/process", files={"file": ("invoice.pdf", b"%PDF-1.4")})
    bill, = response.json()
    assert bill["operation"] == "PENDING_REVIEW"
    assert bill["financial_attributes"]["posting_type"] is None


def test_all_extracted_fields_retain_matching_original_evidence():
    sources = _ocr("invoice.pdf", b"")
    candidate, = _extract(sources)[:1]
    validated, = validate_evidence([candidate], sources)
    for field in ("quantity", "unit_price", "subtotal", "tax", "total"):
        assert getattr(validated, field) == getattr(candidate, field)
        assert any(item.field == field and item.location == "第 1 页" for item in validated.evidence)
    assert validated.review_reasons == []


def test_vendor_classifier_and_unverified_metadata_are_cleared():
    quote = "FileType: PAI-COLOADER-NOTICE; Amount: USD 15.20"
    candidate = ChargeCandidate(
        document_type="PAI-COLOADER-NOTICE", issuer="Made-Up Company", amount="15.20", tax="2.22",
        evidence=[Evidence(field=field, source="bill.pdf", quote=quote)
                  for field in ("document_type", "issuer", "amount", "tax")],
    )
    validated, = validate_evidence([candidate], [SourceBlock(source="bill.pdf", text=quote)])
    assert (validated.document_type, validated.issuer, validated.tax) == (None, None, None)
    assert validated.amount == "15.20"
    assert [item.field for item in validated.evidence] == ["amount"]
    assert "document_type、issuer、tax" in validated.review_reasons[0]


@pytest.mark.parametrize(
    "raw,expected_date",
    [("09/20/2026", "2026-09-20"), ("2026年9月20日", "2026-09-20"), ("09/02/2026", None)],
)
def test_date_evidence_accounts_for_unambiguous_source_format(raw, expected_date):
    candidate_value = "2026-09-02" if expected_date is None else expected_date
    candidate = ChargeCandidate(
        document_date=candidate_value, currency="CNY", payment_term="CC",
        evidence=[
            Evidence(field="document_date", source="bill.pdf", quote=raw),
            Evidence(field="currency", source="bill.pdf", quote="币种：人民币"),
            Evidence(field="payment_term", source="bill.pdf", quote="付款方式：到付"),
        ],
    )
    source = SourceBlock(source="bill.pdf", text=f"日期：{raw}\n币种：人民币\n付款方式：到付")
    validated, = validate_evidence([candidate], [source])
    assert validated.document_date == expected_date
    assert validated.currency == "CNY"
    assert validated.payment_term == "CC"


@pytest.mark.parametrize(("quote", "identifier", "expected_reference"), [
    ("Invoice No.: INV-EXAMPLE-123\nB/L #: EXAMPLEBL583", "INV-EXAMPLE-123", "INV-EXAMPLE-123"),
    ("Invoice No.: INV-EXAMPLE-123\nB/L #: EXAMPLEBL583", "EXAMPLEBL583", None),
    ("Invoice No.: EXAMPLEBL583\nB/L #: EXAMPLEBL583", "EXAMPLEBL583", "EXAMPLEBL583"),
    ('"mblNumber":"EXAMPLEBL583"', "EXAMPLEBL583", None),
    ("主提单号：EXAMPLEBL583", "EXAMPLEBL583", None),
    ("Booking Reference No.: BOOK-123", "BOOK-123", None),
    ("B/L #: DN-001", "DN-001", None),
    ("Invoice No.: 35", "35", "35"),
    ("Invoice No.: 35.01", "35", None),
    ("Invoice\n35.00", "35.00", None),
    ("Handling Fee USD 35.00", "35", None),
    ("请将 DN-001 的费用调整为 USD 40", "DN-001", "DN-001"),
])
def test_document_reference_requires_document_evidence(quote, identifier, expected_reference):
    candidate = ChargeCandidate(
        reference_no=identifier,
        evidence=[Evidence(field="reference_no", source="bill.pdf", quote=quote)],
    )
    validated, = validate_evidence([candidate], [SourceBlock(source="bill.pdf", text=quote)])
    assert validated.reference_no == expected_reference
    if expected_reference is None:
        assert "reference_no" in validated.review_reasons[0]


def test_master_bill_of_lading_keeps_its_own_field():
    quote = '"mblNumber":"EXAMPLEBL583"'
    candidate = ChargeCandidate(
        bill_of_lading_no="EXAMPLEBL583",
        evidence=[Evidence(field="bill_of_lading_no", source="notice.pdf", quote=quote)],
    )
    validated, = validate_evidence([candidate], [SourceBlock(source="notice.pdf", text=quote)])
    assert validated.bill_of_lading_no == "EXAMPLEBL583"
    assert validated.reference_no is None


def test_repeated_quote_does_not_guess_evidence_page():
    quote = "Total: USD 40"
    candidate = ChargeCandidate(
        total="40", evidence=[Evidence(field="total", source="bill.pdf", quote=quote)],
    )
    sources = [
        SourceBlock(source="bill.pdf", location=f"第 {page} 页", text=quote)
        for page in (1, 2)
    ]
    validated, = validate_evidence([candidate], sources)
    assert validated.total is None
    assert not validated.evidence
    assert any("total" in reason for reason in validated.review_reasons)


def test_invalid_existing_ledger_and_missing_key_have_clear_statuses():
    with TestClient(create_app(Settings())) as client:
        assert _demo_request(client, b"{}").status_code == 422
        assert client.post("/api/process", files={"file": ("invoice.pdf", b"%PDF-1.4")}).status_code == 503


@pytest.mark.parametrize("record,field", [
    ({"document_type": 123}, "document_type"),
    ({"transaction_party": {"issuer": {"name": "Destination Agent"}}}, "transaction_party.issuer"),
    ({"charge_details": {"amount": True}}, "charge_details.amount"),
    ({"shipment_info": {"container_no": []}}, "shipment_info.container_no"),
])
def test_ledger_rejects_incorrect_field_types(record, field):
    with TestClient(create_app(Settings())) as client:
        response = _demo_request(client, json.dumps([record]).encode())
    assert response.status_code == 422
    assert field in response.json()["detail"]


def test_ocr_failure_is_not_a_successful_bill_response():
    def broken_ocr(_name, _data):
        raise OcrError("OCR 服务请求失败。")

    with TestClient(create_app(Settings(), extractor=_extract, ocr=broken_ocr)) as client:
        response = client.post("/api/process", files={"file": ("invoice.pdf", b"%PDF-1.4")})
    assert response.status_code == 502
    assert response.json()["detail"] == "OCR 服务请求失败。"


def test_classification_only_ocr_response_does_not_invoke_extraction():
    extractor = Mock()
    app = create_app(Settings(), extractor=extractor, ocr=lambda _name, _data: [])
    with TestClient(app) as client:
        response = client.post("/api/process", files={"file": ("notice.pdf", b"%PDF-1.4")})
    assert response.status_code == 200
    assert response.json() == []
    extractor.assert_not_called()


def test_temporary_attachment_url_lifetime():
    files = TemporaryOcrFiles("https://billing.example.com")
    with files.publish(b"attachment", "application/pdf") as url:
        token = url.rsplit("/", 1)[1]
        assert files.get(token) == (b"attachment", "application/pdf")
    assert files.get(token) is None


def test_deepseek_retry_uses_structured_schema_without_a_live_call():
    extractor = DeepSeekExtractor("test-placeholder", "deepseek-flash")
    assert extractor.chain.last.bound.extra_body == {"thinking": {"type": "disabled"}}
    extractor.chain = Mock()
    evidence = {"field": "changes.amount", "source": "change.eml", "location": "邮件正文", "quote": "调整为 USD 20.00"}
    grouped = {
        "document_info": {"reference_no": "INV-01"},
        "transaction_party": {"issuer": "Destination Agent"},
        "charge_details": {"charge_item": "Doc Fee", "amount": 15.20},
        "extraction_details": {
            "bill_of_lading_no": "BL-01", "payer": "Origin Agent", "quantity": "1",
            "evidence": [evidence], "review_reasons": ["核对来源"],
            "is_amendment": True, "changes": {"amount": "20.00"},
        },
    }
    invalid = {**grouped, "financial_attributes": {"accounting_entity": None, "posting_type": "AP"}}
    extractor.chain.invoke.side_effect = [
        SimpleNamespace(content=json.dumps({"charges": [invalid]}, ensure_ascii=False)),
        SimpleNamespace(content=json.dumps({"charges": [grouped]}, ensure_ascii=False)),
    ]
    candidate, = extractor(_ocr("invoice.pdf", b""))
    assert candidate == ChargeCandidate(
        reference_no="INV-01", bill_of_lading_no="BL-01", issuer="Destination Agent", payer="Origin Agent",
        charge_item="Doc Fee", amount="15.2", quantity="1", evidence=[Evidence(**evidence)],
        review_reasons=["核对来源"], is_amendment=True, changes={"amount": "20.00"},
    )
    assert extractor.chain.invoke.call_count == 2
    prompt_data = json.loads(extractor.chain.invoke.call_args.args[0]["source_data"])
    schema = prompt_data["response_schema"]
    assert set(schema["properties"]) == {"charges"}
    entry_name = schema["properties"]["charges"]["items"]["$ref"].split("/")[-1]
    entry = schema["$defs"][entry_name]
    groups = {group: OUTPUT_FIELDS[group] for group in ("document_info", "transaction_party", "charge_details")}
    assert set(entry["required"]) == {*groups, "extraction_details"}
    for group, fields in groups.items():
        definition = entry["properties"][group]["$ref"].split("/")[-1]
        assert set(schema["$defs"][definition]["properties"]) == set(fields)


def test_deepseek_reports_output_length_limit_without_logging_completion(caplog):
    extractor = DeepSeekExtractor("test-placeholder", "deepseek-flash")
    error = RuntimeError("Private model response")
    error.completion = SimpleNamespace(choices=[SimpleNamespace(finish_reason="length")])
    extractor.chain = Mock()
    extractor.chain.invoke.side_effect = error

    with pytest.raises(ExtractionError, match="输出达到长度上限"):
        extractor(_ocr("invoice.pdf", b""))

    assert "Private model response" not in caplog.text


@pytest.mark.parametrize("finish_reason, expected_amount, calls", [("stop", "40", 1), ("length", "35", 2)])
def test_deepseek_repairs_only_a_completed_response_missing_final_charge_brace(finish_reason, expected_amount, calls):
    extractor = DeepSeekExtractor("test-placeholder", "deepseek-flash")
    charge = {
        "document_info": {},
        "transaction_party": {},
        "charge_details": {"charge_item": "Handling Fee", "amount": "40"},
        "extraction_details": {"review_reasons": ["Check the original document"]},
    }
    complete = json.dumps({"charges": [charge]})
    missing_brace = complete[:-3] + complete[-2:]
    charge["charge_details"]["amount"] = "35"
    extractor.chain = Mock()
    extractor.chain.invoke.side_effect = [
        SimpleNamespace(content=missing_brace, response_metadata={"finish_reason": finish_reason}),
        SimpleNamespace(content=json.dumps({"charges": [charge]}), response_metadata={"finish_reason": "stop"}),
    ]

    candidate, = extractor(_ocr("invoice.pdf", b""))

    assert candidate.amount == expected_amount
    assert candidate.review_reasons == ["Check the original document"]
    assert extractor.chain.invoke.call_count == calls
