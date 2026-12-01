from pydantic import BaseModel, ConfigDict, Field


class SourceBlock(BaseModel):
    source: str
    text: str
    location: str | None = None


class Evidence(BaseModel):
    field: str
    source: str
    quote: str
    location: str | None = None


class DocumentInfo(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, extra="forbid")

    document_type: str | None = None
    reference_no: str | None = None
    document_date: str | None = None


class TransactionParty(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, extra="forbid")

    issuer: str | None = None
    recipient: str | None = None


class ChargeDetails(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, extra="forbid")

    charge_item: str | None = None
    amount: str | None = None
    currency: str | None = None
    payment_term: str | None = None


class ExtractionDetails(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, extra="forbid")

    bill_of_lading_no: str | None = None
    booking_no: str | None = None
    container_no: str | None = None
    payer: str | None = None
    payee: str | None = None
    quantity: str | None = None
    unit_price: str | None = None
    subtotal: str | None = None
    tax: str | None = None
    total: str | None = None
    is_amendment: bool = False
    changes: dict[str, str] = Field(default_factory=dict)
    evidence: list[Evidence] = Field(default_factory=list)
    review_reasons: list[str] = Field(default_factory=list)


class ChargeCandidate(DocumentInfo, TransactionParty, ChargeDetails, ExtractionDetails):
    """Flat candidate used by source verification and billing rules."""


class ExtractedCharge(BaseModel):
    """Fields and evidence extracted from the source material."""

    model_config = ConfigDict(extra="forbid")

    document_info: DocumentInfo
    transaction_party: TransactionParty
    charge_details: ChargeDetails
    extraction_details: ExtractionDetails

    def to_candidate(self) -> ChargeCandidate:
        return ChargeCandidate(
            **self.document_info.model_dump(),
            **self.transaction_party.model_dump(),
            **self.charge_details.model_dump(),
            **self.extraction_details.model_dump(),
        )


class ExtractionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    charges: list[ExtractedCharge] = Field(max_length=250)
