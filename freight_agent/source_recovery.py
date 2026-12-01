"""Recover explicitly quoted charges and document fields from parsed sources."""

import json
import re
from collections import defaultdict
from decimal import Decimal
from typing import Any

from .billing import NUMBER, _compare, _currency, _money
from .extraction import validate_evidence
from .models import ChargeCandidate, Evidence, SourceBlock


_PDF_PAGE = re.compile(r"PDF 第 \d+ 页原文")
_ISO_AMOUNT = re.compile(
    rf"(?:(?P<prefix>[A-Z]{{3}})\s*(?P<after>[+-]?{NUMBER})"
    rf"|(?P<before>[+-]?{NUMBER})\s*(?P<suffix>[A-Z]{{3}}))",
    re.IGNORECASE,
)
_TOTAL_LABEL = re.compile(
    r"^\s*(?:total charges to be paid|grand total|amount due|total amount|应付总额|总计|合计)\s*[:：]?\s*",
    re.IGNORECASE,
)
_DOCUMENT_TITLES = {
    title.casefold(): title for title in ("Debit Note", "Credit Note", "General Notice", "Arrival Notice", "Invoice")
}
_MAIL_CHARGE = re.compile(
    rf"(?P<payer>[^:：]{{1,100}}?)\s+pays?\s+(?P<payee>[^:：]{{1,100}}?)\s*[:：]\s*"
    rf"(?P<fee>[^:：$]{{1,100}}?)\s*(?:(?P<currency>[A-Z]{{3}})\s*|\$\s*)"
    rf"(?P<amount>[+-]?{NUMBER})",
    re.IGNORECASE,
)
_NON_PAYMENT = re.compile(r"\b(?:not|never|no|if|maybe|don't)\b|不要|无需|无须|如果|待确认", re.IGNORECASE)
_MISSING_EVIDENCE = "以下字段缺少可核对的原文证据："


def _evidence(field: str, block: SourceBlock, quote: str) -> Evidence:
    return Evidence(field=field, source=block.source, location=block.location, quote=quote)


def _iso_amount(match: re.Match[str] | None) -> tuple[str, Decimal] | None:
    if match is None:
        return None
    currency = _currency(match["prefix"] or match["suffix"])
    amount = _money(match["after"] or match["before"])
    if currency and amount is not None:
        return currency, amount
    return None


def _mail_charges(block: SourceBlock) -> list[ChargeCandidate]:
    charges = []
    for line in block.text.splitlines():
        match = _MAIL_CHARGE.fullmatch(line.strip())
        if not match or _NON_PAYMENT.search(line):
            continue
        currency = _currency(match["currency"])
        if match["currency"] and currency is None:
            continue
        values = {
            "payer": match["payer"].strip(),
            "payee": match["payee"].strip(),
            "charge_item": match["fee"].strip(),
            "amount": match["amount"],
        }
        if currency:
            values["currency"] = currency
        charges.append(ChargeCandidate(
            **values, evidence=[_evidence(field, block, line) for field in values],
        ))
    return charges


def _pdf_fee_row(pages: list[SourceBlock], fee: str, amount: Decimal) -> tuple[str, Evidence] | None:
    rows = []
    fee_pattern = re.compile(rf"(?<![^\W\d]){re.escape(fee)}(?!\w)", re.IGNORECASE)
    for page in pages:
        for line in page.text.splitlines():
            # Some PDFs concatenate the numeric cell with the following fee cell.
            if not (fee_match := fee_pattern.search(line)):
                continue
            before = line[:fee_match.start()].rstrip()
            after = line[fee_match.end():].lstrip()
            tokens = [_iso_amount(match) for match in _ISO_AMOUNT.finditer(before) if match.end() == len(before)]
            tokens.append(_iso_amount(_ISO_AMOUNT.match(after)))
            currencies = {token[0] for token in tokens if token is not None and token[1] == amount}
            if len(currencies) == 1:
                rows.append((currencies.pop(), _evidence("currency", page, line)))
    return rows[0] if len(rows) == 1 else None


def _pdf_total(pages: list[SourceBlock], currency: str) -> tuple[str, Evidence] | None:
    totals = []
    for page in pages:
        for line in page.text.splitlines():
            label = _TOTAL_LABEL.match(line)
            if not label:
                continue
            value = re.sub(r"\s+CURRENCY\s*[:=]?\s+", " ", line[label.end():].strip(), flags=re.IGNORECASE)
            total = _iso_amount(_ISO_AMOUNT.fullmatch(value))
            if total and total[0] == currency:
                totals.append((str(total[1]), _evidence("total", page, line)))
    return totals[0] if len(totals) == 1 else None


def _pdf_ocr_charges(block: SourceBlock, pages: list[SourceBlock]) -> list[ChargeCandidate]:
    try:
        record = json.loads(block.text)
    except ValueError:
        return []
    if not isinstance(record, dict) or not isinstance(record.get("chargeList"), list):
        return []
    charges = []
    for row in record["chargeList"]:
        if not isinstance(row, dict) or not isinstance(fee := row.get("chargeItem"), str) or not fee.strip():
            continue
        if (amount := _money(row.get("amount"))) is None:
            continue
        # The gateway parser writes each JSON record with these separators. Keep the audit quote exact.
        quote = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        match = _pdf_fee_row(pages, fee.strip(), amount)
        if quote not in block.text or not match:
            continue
        currency, currency_evidence = match
        if (ocr_currency := _currency(row.get("chargeCtr"))) and ocr_currency != currency:
            continue
        evidence = [_evidence("charge_item", block, quote), _evidence("amount", block, quote), currency_evidence]
        values = {"charge_item": fee.strip(), "amount": str(amount), "currency": currency}
        if total := _pdf_total(pages, currency):
            values["total"], total_evidence = total
            evidence.append(total_evidence)
        charges.append(ChargeCandidate(**values, evidence=evidence))
    return charges


def _pdf_title(pages: list[SourceBlock]) -> tuple[str, Evidence] | None:
    titles = {}
    for page in pages:
        header = [line for line in page.text.splitlines() if line.strip()][:5]
        for line in header:
            # A standalone title or a heading in a separate column is stronger than a reference in prose.
            for column in re.split(r"\s{3,}|\t+", line.strip()):
                if title := _DOCUMENT_TITLES.get(column.casefold()):
                    titles.setdefault(title, _evidence("document_type", page, line))
    return next(iter(titles.items())) if len(titles) == 1 else None


def _origins(charge: ChargeCandidate) -> set[str]:
    return {item.source for item in charge.evidence}


def _same_field(field: str, left: Any, right: Any) -> bool:
    return _compare(field, left) == _compare(field, right)


def _same_row(left: ChargeCandidate, right: ChargeCandidate, *, allow_missing: bool = False) -> bool:
    return all(
        (allow_missing and getattr(left, field) is None)
        or _same_field(field, getattr(left, field), getattr(right, field))
        for field in ("charge_item", "amount")
    )


def _merge_fields(charge: ChargeCandidate, supplement: ChargeCandidate) -> ChargeCandidate:
    witnessed_fields = tuple(dict.fromkeys(item.field for item in supplement.evidence))
    fields = {
        field: getattr(supplement, field)
        for field in witnessed_fields
        if getattr(charge, field) is None and getattr(supplement, field) is not None
    }
    reasons = []
    for reason in charge.review_reasons:
        if reason.startswith(_MISSING_EVIDENCE):
            missing = [name for name in reason.removeprefix(_MISSING_EVIDENCE).split("、") if name not in fields]
            if missing:
                reasons.append(_MISSING_EVIDENCE + "、".join(missing))
        else:
            reasons.append(reason)
    for field in witnessed_fields:
        value = getattr(supplement, field)
        actual = getattr(charge, field)
        if actual is not None and value is not None and not _same_field(field, actual, value):
            reason = f"同一费用的 {field} 有冲突原文。"
            if reason not in reasons:
                reasons.append(reason)
    return charge.model_copy(update={
        **fields,
        "evidence": [*charge.evidence, *(item for item in supplement.evidence if item.field in fields)],
        "review_reasons": reasons,
    })


def _merge_rows(
    charges: list[ChargeCandidate], recovered: list[tuple[str, ChargeCandidate]],
) -> list[ChargeCandidate]:
    result = list(charges)
    model_rows = defaultdict(list)
    for index, charge in enumerate(charges):
        for source in _origins(charge):
            model_rows[source].append(index)
    unmatched = defaultdict(list)
    for source, candidate in recovered:
        if not any(_same_row(charges[i], candidate) for i in model_rows[source]):
            unmatched[source].append(candidate)
    for source, candidate in recovered:
        # Compare with the model rows, rather than rows appended by this pass, so distinct source rows survive.
        related = model_rows[source]
        exact = [i for i in related if _same_row(result[i], candidate)]
        if len(exact) == 1:
            index = exact[0]
            if not result[index].is_amendment and not result[index].changes:
                result[index] = _merge_fields(result[index], candidate)
            continue
        partial = [i for i in related if _same_row(result[i], candidate, allow_missing=True)]
        if not exact and len(partial) == 1 and sum(
            _same_row(result[partial[0]], other, allow_missing=True) for other in unmatched[source]
        ) == 1:
            index = partial[0]
            if not result[index].is_amendment and not result[index].changes:
                result[index] = _merge_fields(result[index], candidate)
        elif not exact and not partial and not any(
            charge.is_amendment or charge.changes or
            _same_field("charge_item", charge.charge_item, candidate.charge_item)
            for charge in (result[i] for i in related)
        ):
            result.append(candidate)
    return result


def recover_charge_candidates(charges: list[ChargeCandidate], sources: list[SourceBlock]) -> list[ChargeCandidate]:
    """Supplement verified model results with amounts and titles directly supported by source text."""
    pdf_pages: dict[str, list[SourceBlock]] = defaultdict(list)
    for block in sources:
        if block.location and _PDF_PAGE.fullmatch(block.location):
            pdf_pages[block.source].append(block)
    discovered = []
    for block in sources:
        if block.location == "邮件正文":
            candidates = _mail_charges(block)
        elif block.location and block.location.startswith("OCR 单据") and block.source in pdf_pages:
            candidates = _pdf_ocr_charges(block, pdf_pages[block.source])
        else:
            continue
        discovered.extend((block.source, candidate) for candidate in candidates)

    verified = validate_evidence([candidate for _, candidate in discovered], sources)
    recovered = {}
    for (source, _), row in zip(discovered, verified):
        if row.charge_item is None or row.amount is None:
            continue
        line = next(
            (item for item in row.evidence if item.field == "currency"),
            next(item for item in row.evidence if item.field == "amount"),
        )
        identity = source, line.location, line.quote, row.charge_item, _money(row.amount)
        recovered.setdefault(identity, (source, row))
    result = _merge_rows(charges, list(recovered.values()))
    titles = {source: title for source, pages in pdf_pages.items() if (title := _pdf_title(pages))}
    totals: dict[tuple[str, str], tuple[str, Evidence] | None] = {}
    for index, charge in enumerate(result):
        pdf_origins = [source for source in _origins(charge) if source in pdf_pages]
        if len(pdf_origins) != 1:
            continue
        source = pdf_origins[0]
        values = {}
        evidence = []
        if charge.document_type is None and source in titles:
            values["document_type"], item = titles[source]
            evidence.append(item)
        if charge.currency:
            key = source, charge.currency
            if key not in totals:
                totals[key] = _pdf_total(pdf_pages[source], charge.currency)
            if totals[key]:
                values["total"], item = totals[key]
                evidence.append(item)
        if evidence:
            supplement, = validate_evidence([ChargeCandidate(**values, evidence=evidence)], sources)
            result[index] = _merge_fields(charge, supplement)
    return result
