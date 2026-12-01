from pathlib import Path

from .models import ChargeCandidate, Evidence, SourceBlock


SAMPLE_DIR = Path(__file__).resolve().parents[1] / "samples"
DEMO_COMPANY = "Origin Agent"

_OCR_TEXT = """Debit Note DN-202609-001
Document Date: 2026-09-20
Issuer: Destination Agent
Recipient: Origin Agent
Handling Fee USD 35.00 PP
"""


def read_demo_pdf(filename: str, _data: bytes) -> list[SourceBlock]:
    return [SourceBlock(source=filename, location="第 1 页", text=_OCR_TEXT)]


def extract_demo(sources: list[SourceBlock]) -> list[ChargeCandidate]:
    email = next(source for source in sources if source.location == "邮件正文")
    pdf = next(source for source in sources if source.source.endswith(".pdf"))
    fee = "Handling Fee USD 35.00 PP"
    pdf_quotes = {
        "document_type": "Debit Note DN-202609-001",
        "reference_no": "Debit Note DN-202609-001",
        "document_date": "Document Date: 2026-09-20",
        "issuer": "Issuer: Destination Agent",
        "recipient": "Recipient: Origin Agent",
        "charge_item": fee,
        "amount": fee,
        "currency": fee,
        "payment_term": fee,
    }
    email_quotes = {
        "changes.amount": "由 USD 35 调整为 USD 40",
        "payer": "由 Origin Agent 向 Destination Agent 付款",
        "payee": "由 Origin Agent 向 Destination Agent 付款",
    }
    return [
        ChargeCandidate(
            document_type="Debit Note", reference_no="DN-202609-001", document_date="2026-09-20",
            issuer="Destination Agent", recipient="Origin Agent", charge_item="Handling Fee",
            amount="35.00", currency="USD", payment_term="PP", payer="Origin Agent",
            payee="Destination Agent", is_amendment=True, changes={"amount": "40.00"},
            evidence=[
                Evidence(field=field, source=block.source, location=block.location, quote=quote)
                for block, quotes in ((pdf, pdf_quotes), (email, email_quotes))
                for field, quote in quotes.items()
            ],
        )
    ]
