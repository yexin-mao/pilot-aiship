from __future__ import annotations

import re
import unicodedata
from datetime import date
from decimal import Decimal
from typing import Any

import pycountry

from .models import ChargeCandidate


OPTIONAL_DOCUMENT_FIELDS = ("bill_of_lading_no", "booking_no", "container_no")
OPTIONAL_AMOUNT_LABELS = {
    "quantity": "数量",
    "unit_price": "单价",
    "subtotal": "小计",
    "tax": "税额",
    "total": "总计",
}
OPTIONAL_AMOUNT_FIELDS = tuple(OPTIONAL_AMOUNT_LABELS)
SUMMARY_FIELDS = ("subtotal", "tax", "total")
OUTPUT_FIELDS = {
    "document_info": ("document_type", "reference_no", "document_date"),
    "transaction_party": ("issuer", "recipient"),
    "charge_details": ("charge_item", "amount", "currency", "payment_term"),
    "financial_attributes": ("accounting_entity", "posting_type"),
}
FIELD_GROUPS = {
    **OUTPUT_FIELDS,
    "document_info": (*OUTPUT_FIELDS["document_info"], *OPTIONAL_DOCUMENT_FIELDS),
    "charge_details": (*OUTPUT_FIELDS["charge_details"], *OPTIONAL_AMOUNT_FIELDS),
}
DOCUMENT_FIELDS = tuple(field for fields in FIELD_GROUPS.values() for field in fields)
PATCH_FIELDS = tuple(field for field in DOCUMENT_FIELDS if field not in {"accounting_entity", "posting_type"})
EXTRACTED_FIELDS = PATCH_FIELDS + ("payer", "payee")
NUMBER_FIELDS = ("amount", *OPTIONAL_AMOUNT_FIELDS)
NUMBER = r"(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)"
AMOUNT_RE = re.compile(rf"[+-]?{NUMBER}")
_ISO_CURRENCY_CODES = "|".join(currency.alpha_3 for currency in pycountry.currencies)
QUOTED_AMOUNT_RE = re.compile(
    rf"(?<![\d.,])(?:[+-]?{NUMBER}|\({NUMBER}\))"
    rf"(?:(?![\dA-Za-z]|[.,]\d)|(?=(?i:{_ISO_CURRENCY_CODES})(?![\dA-Za-z])))"
)
_CHANGE_VERB = r"(?:chang(?:e|ed)|updat(?:e|ed)|adjust(?:ed)?|revis(?:e|ed)|amend(?:ed)?|correct(?:ed)?)"
CHANGE_TARGET_RE = re.compile(
    r"改为|改成|改到|改至|修改为|更正为|调整为|调整到|调整至|更新为|更新至|变更为|变更至"
    rf"|\b{_CHANGE_VERB}\b(?:(?!\b(?:{_CHANGE_VERB}|but)\b)[^;\n。！？!?]){{0,120}}?\bto\b"
    r"|\b(?:new|updated|revised|corrected|amended)\s+[^;\n:!?]{1,40}?\s*(?:\bis\b|[:=])",
    re.IGNORECASE,
)
_CHANGE_FIELD_LABELS = re.compile("|".join(
    rf"(?P<{field}>{label})" for field, label in (
        ("quantity", r"\b(?:qty|quantity|units?)\b|数量|件数"),
        ("unit_price", r"\b(?:unit\s+(?:price|rate)|price\s+per\s+unit|rate)\b|单价|费率"),
        ("subtotal", r"\bsub[ -]?total\b|未税合计|小计"),
        ("tax", r"\b(?:tax(?:\s+amount)?|vat|gst)\b|税额|税费"),
        ("total", r"\b(?:(?:grand\s+)?total(?:\s+amount)?|amount\s+due)\b|总计|合计|应付总额"),
        ("amount", r"\b(?:(?:line\s+)?amount|charge\s+amount)\b|(?:行|费用)?金额|费用数额"),
        ("currency", r"\bcurrency(?:\s+code)?\b|币种|货币"),
        ("payment_term", r"\b(?:payment\s+(?:terms?|method)|freight\s+terms?)\b|付款方式|付款条件|支付方式"),
        ("charge_item", r"\b(?:charge|fee)\s+(?:name|item|description)\b|费用名称|费用项目"),
        ("document_type", r"\b(?:document|invoice)\s+type\b|单据类型|单证类型"),
        ("document_date", r"\b(?:document|invoice|debit note|credit note)\s+date\b|单据日期|开票日期"),
        ("reference_no", r"\b(?:document|invoice|reference)\s+(?:number|no\.?|#)|单据号|单据编号|发票号"),
        ("bill_of_lading_no", r"\b(?:bill\s+of\s+lading|[mh]?b\/?l)(?:\s+(?:number|no\.?|#))?\b|提单号"),
        ("booking_no", r"\bbooking\s+(?:number|no\.?|#)|订舱号"),
        ("container_no", r"\bcontainer\s+(?:number|no\.?|#)|箱号"),
        ("issuer", r"\bissuer\b|签发方|开票方"),
        ("recipient", r"\brecipient\b|接收方|收件方"),
    )
), re.IGNORECASE)
_CHANGE_CLAUSE_SPLIT_RE = re.compile(r"[。；;!?！？\n]|(?<=\.)\s+(?=(?i:please|change|update|adjust|revise|correct)\b)")
_CHANGE_CONTEXT_BOUNDARY = re.compile(r"(?<!\d)[,，]|[,，](?!\d)|\b(?:but|however)\b|但是", re.IGNORECASE)
_CHANGE_DOCUMENT_NO = re.compile(
    r"(?<![a-z0-9-])(?:(?:invoice|debit\s+note|credit\s+note|document|notice)\s*"
    r"(?:number|no\.?|#)|(?:单据|账单|发票|借记单|贷记单)(?:编号|号码|号))"
    r"\s*[:=#]?\s*(?P<labelled>[a-z0-9]*\d[a-z0-9]*(?:[-_./][a-z0-9]+)*)"
    r"|(?<![a-z0-9-])(?P<prefixed>(?:dn|cn|inv)[-‐‑‒–—−_/][a-z0-9]+(?:[-_./][a-z0-9]+)*)",
    re.IGNORECASE,
)
_EXPLICIT_MONEY_TARGET = re.compile(
    rf"\s*(?:(?:{_ISO_CURRENCY_CODES}|RMB|人民币|美元|欧元|港币|[\$€£¥])\s*[+-]?{NUMBER}"
    rf"|[+-]?{NUMBER}\s*(?:{_ISO_CURRENCY_CODES}|RMB|人民币|美元|欧元|港币)(?![A-Za-z0-9]))",
    re.IGNORECASE,
)
_EXPLICIT_PAYMENT_TARGET = re.compile(r"\s*(?:PP|CC|prepaid|collect)(?![a-zA-Z])|\s*(?:预付|到付)", re.IGNORECASE)
CHANGE_NEGATION_RE = re.compile(
    r"不要|无需|无须|不必|请勿|不得|不应|暂不"
    r"|\b(?:do not|don't|must not|should not|no need to|not to)\b",
    re.IGNORECASE,
)
OCR_DIGIT_LOOKALIKES = str.maketrans("OI", "01")
CURRENCY_ALIASES = {"RMB": "CNY", "人民币": "CNY", "美元": "USD", "欧元": "EUR", "港币": "HKD"}
PAYMENT_ALIASES = {
    "pp": "PP", "prepaid": "PP", "freightprepaid": "PP", "预付": "PP",
    "ppprepaid": "PP", "prepaidpp": "PP", "pp预付": "PP", "预付pp": "PP",
    "cc": "CC", "collect": "CC", "freightcollect": "CC", "到付": "CC",
    "cccollect": "CC", "collectcc": "CC", "cc到付": "CC", "到付cc": "CC",
}


def _text(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value)).strip() if value is not None else ""


def _key(value: Any) -> str:
    return "".join(char for char in _text(value).casefold() if char.isalnum())


def _identifier(value: Any) -> str:
    normalized = _text(value).upper().translate(str.maketrans("‐‑‒–—−", "------"))
    return "".join(normalized.split())


_CHARGE_NAMES = (
    ("Handling Charge", ("Handling Fee", "H/D Fee", "Handling Charge")),
    ("Documentation Fee", ("Doc Fee", "Documentation Fee")),
    ("Terminal Handling Charge", ("THC", "Terminal Handling Charge")),
    ("Trucking Charge", ("Trucking Fee", "Trucking Charge")),
    ("Customs Clearance Fee", ("Customs Fee", "Customs Clearance Fee")),
    ("Storage Charge", ("Storage Fee", "Storage Charge")),
)
CHARGE_ALIASES = {_key(alias): standard for standard, aliases in _CHARGE_NAMES for alias in aliases}
_CHANGE_CHARGE_NAME = re.compile(
    r"(?<![a-z0-9])(?:" + "|".join(
        re.escape(alias).replace(r"\ ", r"\s+")
        for alias in sorted((alias for _, aliases in _CHARGE_NAMES for alias in aliases), key=len, reverse=True)
    ) + r")(?![a-z0-9])",
    re.IGNORECASE,
)
DOCUMENT_SUMMARY_LABELS = {
    "subtotal": "subtotal", "小计": "subtotal", "未税合计": "subtotal",
    "tax": "tax", "salestax": "tax", "totaltax": "tax", "税额": "tax", "税费合计": "tax",
    "total": "total", "grandtotal": "total", "invoicetotal": "total", "amountdue": "total",
    "totaldue": "total", "合计": "total", "总计": "total", "应付总额": "total", "价税合计": "total",
}


def _money(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() and abs(value.adjusted()) < 30 else None
    if isinstance(value, (int, float)):
        return _money(Decimal(str(value)))
    text = _text(value).replace("−", "-")
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    if len(text) > 40 or not AMOUNT_RE.fullmatch(text):
        return None
    return _money(Decimal(text.replace(",", "")))


def amount_in_quote(value: str, quote: str) -> bool:
    amount = _money(value)
    return amount is not None and any(
        _money(match.group()) == amount for match in QUOTED_AMOUNT_RE.finditer(_text(quote))
    )


def _currency(value: Any) -> str | None:
    text = _text(value).upper()
    code = CURRENCY_ALIASES.get(text, text)
    return code if len(code) == 3 and pycountry.currencies.get(alpha_3=code) else None


def _date(value: Any) -> str | None:
    text = _identifier(value).replace("/", "-").replace("年", "-").replace("月", "-").removesuffix("日")
    match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if match is None:
        return None
    try:
        return date(*map(int, match.groups())).isoformat()
    except ValueError:
        return None


def _normalize(field: str, value: Any) -> Any:
    if field in NUMBER_FIELDS:
        return _money(value)
    if field == "currency":
        return _currency(value)
    if field == "payment_term":
        return PAYMENT_ALIASES.get(_key(value))
    if field == "document_date":
        return _date(value)
    if field == "charge_item":
        return CHARGE_ALIASES.get(_key(value), _text(value) or None)
    return _text(value) or None


def _compare(field: str, value: Any) -> Any:
    value = _normalize(field, value)
    if field in ("reference_no", *OPTIONAL_DOCUMENT_FIELDS):
        return _identifier(value)
    if field in ("charge_item", "issuer", "recipient", "payer", "payee", "document_type", "accounting_entity"):
        return _key(value)
    return value


def invalid_existing_field(record: dict[str, Any]) -> str | None:
    groups = {**FIELD_GROUPS, "shipment_info": OPTIONAL_DOCUMENT_FIELDS}
    for group, fields in groups.items():
        nested = record.get(group)
        if nested is not None and not isinstance(nested, dict):
            return group
        for field in fields:
            value = (nested or {}).get(field, record.get(field))
            types = (str, int, float, Decimal) if field in NUMBER_FIELDS else (str,)
            if value is not None and (isinstance(value, bool) or not isinstance(value, types)):
                return f"{group}.{field}" if field in (nested or {}) else field
    return None


def _existing_values(record: dict[str, Any]) -> dict[str, Any]:
    values = {}
    for group, fields in FIELD_GROUPS.items():
        nested = record.get(group)
        nested = nested if isinstance(nested, dict) else {}
        for field in fields:
            values[field] = nested.get(field, record.get(field))

    shipment_info = record.get("shipment_info")
    if isinstance(shipment_info, dict):
        for field in OPTIONAL_DOCUMENT_FIELDS:
            values[field] = values[field] or shipment_info.get(field)

    for field in NUMBER_FIELDS:
        values[field] = _money(values[field])
    return values


def _match_keys(values: dict[str, Any]) -> tuple[tuple[str, tuple[Any, ...]], ...]:
    fee = _compare("charge_item", values.get("charge_item"))
    currency = _currency(values.get("currency"))
    issuer = _key(values.get("issuer"))
    recipient = _key(values.get("recipient"))
    document_date = _date(values.get("document_date"))
    amount = _money(values.get("amount"))
    keys = (
        ("单据编号与费用名称", (_identifier(values.get("reference_no")), fee)),
        ("提单号、费用名称与币种", (_identifier(values.get("bill_of_lading_no")), fee, currency)),
        ("订舱号、费用名称与币种", (_identifier(values.get("booking_no")), fee, currency)),
        ("箱号、交易双方、日期与金额", (
            _identifier(values.get("container_no")), issuer, recipient, document_date, amount,
        )),
    )
    return tuple((rule, key) for rule, key in keys if all(value not in (None, "") for value in key))


def _match(
    values: dict[str, Any], index: dict[tuple[str, tuple[Any, ...]], list[int]],
) -> tuple[int | None, str | None]:
    for rule, key in _match_keys(values):
        candidates = index.get((rule, key), [])
        if len(candidates) > 1:
            return None, f"按{rule}匹配到 {len(candidates)} 条原账单，需确认目标记录。"
        if candidates:
            return candidates[0], f"按{rule}唯一匹配到原账单。"
    return None, None


def _ocr_match_key(business_key: tuple[str, tuple[Any, ...]]) -> tuple[str, tuple[Any, ...]]:
    rule, (identifier, *details) = business_key
    return rule, (identifier.translate(OCR_DIGIT_LOOKALIKES), *details)


def _change_targets(quote: str):
    for clause in _CHANGE_CLAUSE_SPLIT_RE.split(quote):
        markers = list(CHANGE_TARGET_RE.finditer(clause))
        previous_end = 0
        for index, marker in enumerate(markers):
            context = clause[previous_end:marker.start()]
            previous_end = marker.end()
            local_context = _CHANGE_CONTEXT_BOUNDARY.split(context)[-1]
            before_target = local_context + marker.group()
            if CHANGE_NEGATION_RE.search(before_target):
                continue
            next_start = markers[index + 1].start() if index + 1 < len(markers) else len(clause)
            target = clause[marker.end():next_start]
            # English change markers include the named subject; Chinese markers follow the subject.
            label = _CHANGE_FIELD_LABELS.search(marker.group())
            if label is None:
                preceding_labels = list(_CHANGE_FIELD_LABELS.finditer(local_context))
                label = preceding_labels[-1] if preceding_labels else None
            if label:
                yield label.lastgroup, target, before_target
            elif _EXPLICIT_MONEY_TARGET.match(target):
                yield "amount", target, before_target
            elif _EXPLICIT_PAYMENT_TARGET.match(target):
                yield "payment_term", target, before_target


def _matches_change_target(field: str, value: Any, quote: str) -> bool:
    if field in NUMBER_FIELDS:
        amount = QUOTED_AMOUNT_RE.search(quote)
        return amount is not None and _money(amount.group()) == value
    if field == "currency":
        codes = re.finditer(r"(?<![A-Za-z])[A-Za-z]{3}(?![A-Za-z])|人民币|美元|欧元|港币", quote)
        return next((code for match in codes if (code := _currency(match.group()))), None) == value
    if field == "payment_term":
        return _normalize(field, quote.strip()) == value or any(
            standard == value and re.match(rf"\s*{re.escape(alias)}(?![a-z])", quote.casefold())
            for alias, standard in PAYMENT_ALIASES.items()
        )
    if field == "charge_item":
        return _key(value) in _key(quote) or any(
            standard == value and alias in _key(quote) for alias, standard in CHARGE_ALIASES.items()
        )
    return _key(value) in _key(quote)


def _matching_change_clauses(evidence: Any, field: str, value: Any):
    if evidence.field != f"changes.{field}" or not (_text(evidence.source) and _text(evidence.quote)):
        return
    for named_field, target, before_target in _change_targets(_text(evidence.quote)):
        if field == named_field and _matches_change_target(field, value, target):
            yield before_target, target


def _explicit_previous_number(clause: str) -> Decimal | None:
    fragments = re.split(r"\bfrom\b|由|从", clause, flags=re.IGNORECASE)
    if len(fragments) > 1:
        amount = QUOTED_AMOUNT_RE.search(fragments[-1])
        if amount:
            return _money(amount.group())
    return None


def _validated_changes(charge: ChargeCandidate, reasons: list[str], previous: dict | None) -> dict[str, Any]:
    changes = {}
    previous = previous or {}
    reference = _identifier(previous.get("reference_no") or charge.reference_no)
    fee = _normalize("charge_item", previous.get("charge_item") or charge.charge_item)
    for field, requested in charge.changes.items():
        if field not in PATCH_FIELDS:
            reasons.append(f"变更字段 {field} 需要复核。")
            continue
        value = _normalize(field, requested)
        clauses = (
            [clause for evidence in charge.evidence for clause in _matching_change_clauses(evidence, field, value)]
            if value is not None else []
        )
        if not clauses:
            reasons.append(f"变更字段 {field} 缺少可核验的目标值或原文依据。")
            continue
        for before_target, target in clauses:
            references = {
                _identifier(match["labelled"] or match["prefixed"])
                for match in _CHANGE_DOCUMENT_NO.finditer(before_target if field == "reference_no" else before_target + target)
            }
            fees = {CHARGE_ALIASES[_key(match.group())] for match in _CHANGE_CHARGE_NAME.finditer(
                before_target if field == "charge_item" else before_target + target
            )}
            if references and references != {reference}:
                reasons.append("改单指令中的单据编号与匹配到的原账单不一致。")
                break
            if fees and fees != {fee}:
                reasons.append("改单指令中的费用名称与匹配到的费用不一致。")
                break
        else:
            old_value = _money(previous.get(field)) if field in NUMBER_FIELDS else None
            claimed_values = {_explicit_previous_number(clause) for clause, _ in clauses} - {None} if old_value is not None else set()
            if old_value != value and claimed_values and claimed_values != {old_value}:
                reasons.append(f"原账单的 {field} 与材料所述原值不一致。")
                continue
            changes[field] = value
    return changes


def _direction(
    payer: str | None, payee: str | None, entity: str | None, aliases: tuple[str, ...],
) -> tuple[str | None, bool]:
    if not entity or not (payer or payee):
        return None, False
    names = {_key(name) for name in (entity, *aliases) if _key(name)}
    pays = _key(payer) in names
    receives = _key(payee) in names
    if pays and receives:
        return None, True
    if pays:
        return "AP", False
    if receives:
        return "AR", False
    return None, bool(payer and payee)


def _same_price_table_rows(
    group: list[ChargeCandidate], table_rows: dict[tuple[str, str], dict[str, set[int]]],
) -> list[list[ChargeCandidate]]:
    distinct_tables = [(origin, rows) for origin, rows in table_rows.items() if len(rows) > 1]
    if not distinct_tables:
        return [group]
    if len(distinct_tables) == 1:
        (source, _), rows = distinct_tables[0]
        all_rows = list(rows.values())
        assigned = set().union(*all_rows)
        unassigned = set(range(len(group))) - assigned
        located = set().union(*(positions for rows in table_rows.values() for positions in rows.values()))
        if len(assigned) == sum(len(row) for row in all_rows) and unassigned.isdisjoint(located):
            # A source can show the same charge again without supplying a second row identity.
            witnessed = [group[position] for position in assigned]
            signatures = [row.model_dump(exclude={"evidence", "review_reasons"}) for row in witnessed]
            witnessed_quotes = {
                _key(item.quote) for row in witnessed for item in row.evidence
                if item.field in {"amount", "charge_item"} and item.source == source
            }
            duplicates = [group[position] for position in unassigned]
            if all(not row.review_reasons and row.model_dump(exclude={"evidence", "review_reasons"}) in signatures
                   and any(item.field in {"amount", "charge_item"} and item.source == source
                           and _key(item.quote) in witnessed_quotes for item in row.evidence)
                   for row in duplicates):
                return [[group[position] for position in sorted(row)] for row in all_rows]
    reason = "发现同名同金额费用，但不能唯一对应原表的明细行。"
    return [[group[0].model_copy(update={"review_reasons": [*group[0].review_reasons, reason]}), *group[1:]]]


def _split_distinct_fee_rows(group: list[ChargeCandidate]) -> list[list[ChargeCandidate]]:
    by_amount: dict[Decimal, list[ChargeCandidate]] = {}
    rows: dict[tuple[str, str], dict[str, set[Decimal]]] = {}
    table_rows: dict[tuple[str, str], dict[str, set[int]]] = {}
    for position, charge in enumerate(group):
        amount = _money(charge.amount)
        fee = _key(charge.charge_item)
        if amount is None or not fee or charge.is_amendment or charge.changes:
            return [group]
        by_amount.setdefault(amount, []).append(charge)
        for item in charge.evidence:
            if item.field not in {"amount", "charge_item"} or not item.source or not item.location:
                continue
            row_location = re.fullmatch(r"(.*)第\s*\d+\s*行", item.location)
            origin = item.source, row_location[1] if row_location else item.location
            for line in item.quote.splitlines():
                line = " ".join(_text(line).casefold().split())
                numbers = list(QUOTED_AMOUNT_RE.finditer(line))
                if numbers and fee in _key(line) and _money(numbers[-1].group()) == amount:
                    row = item.location if row_location else line
                    rows.setdefault(origin, {}).setdefault(row, set()).add(amount)
                    if row_location:
                        table_rows.setdefault(origin, {}).setdefault(row, set()).add(position)

    if len(by_amount) == 1:
        return _same_price_table_rows(group, table_rows)
    # A single page or table must account for every amount on individually supported rows.
    for location_rows in rows.values():
        supported = set()
        for row, amounts in location_rows.items():
            if len(amounts) != 1:
                continue
            if any(row != other and (row in other or other in row) and alternatives != amounts
                   for other, alternatives in location_rows.items()):
                continue
            supported.update(amounts)
        if supported == by_amount.keys():
            return list(by_amount.values())
    return [group]


def _merged_candidates(
    charges: list[ChargeCandidate], index: dict[tuple[str, tuple[Any, ...]], list[int]],
) -> list[ChargeCandidate]:
    groups: dict[Any, list[ChargeCandidate]] = {}
    matched = set()
    for position, charge in enumerate(charges):
        fields = charge.model_dump()
        keys = _match_keys(fields)
        previous, match_note = _match(fields, index)
        if previous is not None:
            identity = ("existing", previous)
        elif keys:
            identity = keys[0]
        else:
            citations = frozenset(item for item in _amount_citations(charge, "amount") if item[2])
            if citations:
                fee = _compare("charge_item", charge.charge_item)
                identity = ("source row", fee, _currency(charge.currency), citations)
            else:
                identity = ("unidentified", position)
        groups.setdefault(identity, []).append(charge)
        if match_note:
            matched.add(identity)

    rows = []
    for identity, group in groups.items():
        distinct = _split_distinct_fee_rows(group) if len(group) > 1 else [group]
        if len(distinct) > 1 and identity in matched:
            reason = "多个费用明细行可能对应同一原账单，需核对目标记录。"
            first = group[0].model_copy(update={"review_reasons": [*group[0].review_reasons, reason]})
            distinct = [[first, *group[1:]]]
        rows.extend(distinct)
    merged = []
    for group in rows:
        if len(group) == 1:
            merged.append(group[0])
            continue
        reasons = [reason for charge in group for reason in charge.review_reasons]
        values = {}
        for field in EXTRACTED_FIELDS:
            variants = [getattr(charge, field) for charge in group if _text(getattr(charge, field))]
            if variants:
                values[field] = variants[0]
                if len({_compare(field, value) for value in variants}) > 1:
                    reasons.append(f"同一费用的 {field} 有冲突值。")
        changes = {}
        for charge in group:
            for field, value in charge.changes.items():
                if field in changes and _compare(field, changes[field]) != _compare(field, value):
                    reasons.append(f"同一费用的 {field} 有冲突变更目标。")
                changes.setdefault(field, value)

        merged.append(group[0].model_copy(update={
            **values,
            "changes": changes,
            "is_amendment": any(charge.is_amendment for charge in group),
            "evidence": [evidence for charge in group for evidence in charge.evidence],
            "review_reasons": list(dict.fromkeys(reasons)),
        }))
    return merged


def _quantity_amount_mismatch(quantity: Any, unit_price: Any, amount: Any) -> bool:
    quantity, unit_price, amount = map(_money, (quantity, unit_price, amount))
    return (
        quantity is not None and unit_price is not None and amount is not None
        and abs(quantity * unit_price - amount) > Decimal("0.01")
    )


def _summary_line_amount(subtotal: Decimal | None, tax: Decimal | None, total: Decimal | None) -> Decimal | None:
    if subtotal is not None:
        return subtotal
    if total is not None and tax is not None:
        return total - tax
    return total


def _summary_issues(totals: tuple, line_amount: Decimal | None) -> list[str]:
    subtotal, tax, total = totals
    issues = []
    if all(value is not None for value in totals) and abs(subtotal + tax - total) > Decimal("0.01"):
        issues.append("小计、税额和总计不一致。")
    expected = _summary_line_amount(subtotal, tax, total)
    if expected is not None and line_amount is not None and line_amount != expected:
        issues.append("费用明细金额之和与单据合计不一致。")
    return issues


def _document_amount_key(reference_no: Any, issuer: Any, currency: Any, position: int) -> tuple:
    reference = _identifier(reference_no)
    code = _currency(currency)
    return (reference, _key(issuer), code) if reference and code else (position,)


def _amount_checks(charges: list[ChargeCandidate]) -> dict[int, list[str]]:
    issues: dict[int, list[str]] = {position: [] for position in range(len(charges))}
    groups: dict[tuple[Any, ...], list[int]] = {}
    for position, charge in enumerate(charges):
        for field in NUMBER_FIELDS:
            value = getattr(charge, field)
            text = _text(value)
            if text and _money(value) is None:
                if _money(text.upper().translate(OCR_DIGIT_LOOKALIKES)) is not None:
                    issues[position].append(f"{field} 疑似有 OCR 混淆字符（0/O 或 1/I）。")
                else:
                    issues[position].append(f"{field} 无法解析为有效数字。")
        if _quantity_amount_mismatch(charge.quantity, charge.unit_price, charge.amount):
            issues[position].append("数量乘以单价与费用金额不一致。")

        key = _document_amount_key(charge.reference_no, charge.issuer, charge.currency, position)
        if len(key) == 1 and (currency := _currency(charge.currency)):
            for field in ("subtotal", "total"):
                citations = {item for item in _amount_citations(charge, field) if item[2]}
                if len(citations) == 1:
                    key = ("summary evidence", currency, citations.pop())
                    break
        groups.setdefault(key, []).append(position)

    for positions in groups.values():
        charges_in_group = [charges[position] for position in positions]
        values = {
            field: {_money(getattr(charge, field)) for charge in charges_in_group} - {None}
            for field in SUMMARY_FIELDS
        }
        group_issues = []
        if any(len(variants) > 1 for variants in values.values()):
            group_issues.append("同一单据的合计字段有冲突值。")
        else:
            totals = tuple(next(iter(values[field]), None) for field in SUMMARY_FIELDS)
            amounts = [_money(charge.amount) for charge in charges_in_group]
            can_total_lines = len(positions) > 1 or len(charges) == 1 or bool(_identifier(charges_in_group[0].reference_no))
            line_amount = sum(amounts, Decimal(0)) if can_total_lines and all(amount is not None for amount in amounts) else None
            group_issues = _summary_issues(totals, line_amount)
        for position in positions:
            issues[position].extend(group_issues)
    return issues


def _updated_summary_issues(old_rows: list[dict], updates: dict[int, tuple[int, dict]]) -> dict[int, list[str]]:
    groups: dict[tuple, list[dict]] = {}
    keys = []
    for position, row in enumerate(old_rows):
        key = _document_amount_key(row["reference_no"], row["issuer"], row["currency"], position)
        keys.append(key)
        groups.setdefault(key, []).append(row)

    document_updates: dict[tuple, dict[int, tuple[int, dict]]] = {}
    for position, update in updates.items():
        old_position, _ = update
        document_updates.setdefault(keys[old_position], {})[position] = update

    issues = {}
    for key, changes in document_updates.items():
        patches = [patch for _, patch in changes.values()]
        if not any(patch.keys() & {"amount", *SUMMARY_FIELDS} for patch in patches):
            continue
        inherited = [{row[field] for row in groups[key] if row[field] is not None} for field in SUMMARY_FIELDS]
        revised = [{patch[field] for patch in patches if field in patch} for field in SUMMARY_FIELDS]
        totals = [new or old for new, old in zip(revised, inherited)]
        if any(len(values) > 1 for values in (*inherited, *totals)):
            group_issues = ["同一单据的合计字段有冲突值。"]
        else:
            old_total = _summary_line_amount(*(next(iter(values), None) for values in inherited))
            amount_changes = [
                (old_rows[old_position]["amount"], patch["amount"])
                for old_position, patch in changes.values() if "amount" in patch
            ]
            # Apply the net change to the ledger subtotal, even when only some fee rows were supplied.
            line_amount = None
            if old_total is not None and all(old is not None for old, _ in amount_changes):
                line_amount = old_total + sum(new - old for old, new in amount_changes)
            group_issues = _summary_issues(tuple(next(iter(values), None) for values in totals), line_amount)
        if group_issues:
            for position in changes:
                issues[position] = group_issues
    return issues


def _amount_citations(charge: ChargeCandidate, field: str) -> set[tuple[Decimal, str, str | None, str]]:
    value = getattr(charge, field)
    amount = _money(value)
    if amount is None:
        return set()
    return {
        (amount, item.source, item.location, " ".join(_text(item.quote).casefold().split()))
        for item in charge.evidence
        if item.field == field and item.source and amount_in_quote(value, item.quote)
    }


def _without_document_summary_rows(charges: list[ChargeCandidate]) -> list[ChargeCandidate]:
    tax_citations = {
        citation
        for charge in charges
        if _key(charge.charge_item) not in DOCUMENT_SUMMARY_LABELS
        for citation in _amount_citations(charge, "tax")
    }
    line_items = []
    for charge in charges:
        kind = DOCUMENT_SUMMARY_LABELS.get(_key(charge.charge_item))
        amount_citations = _amount_citations(charge, "amount") if kind else set()
        if not amount_citations or charge.is_amendment or charge.changes or charge.quantity or charge.unit_price:
            line_items.append(charge)
            continue
        # A generic tax can be an actual line item. Confirm the same cited row is a document tax.
        if kind == "tax" and not amount_citations & tax_citations:
            line_items.append(charge)
    return line_items


def _record(
    operation: str, values: dict[str, Any], charge: ChargeCandidate, reasons: list[str],
    approved_changes: dict[str, Any],
) -> dict[str, Any]:
    audit = list(reasons)
    if charge.charge_item:
        audit.append(f"原始费用名称为 {charge.charge_item}。")
    for field, label in OPTIONAL_AMOUNT_LABELS.items():
        if (number := _money(approved_changes.get(field, getattr(charge, field)))) is not None:
            audit.append(f"识别字段 {label}\n{number:f}")
    for item in charge.evidence:
        source = " · ".join(" ".join(part.split()) for part in (item.source, item.location) if part)
        audit.append(f"原文证据 {source}\n{item.quote.strip()}")
    payment_term = values.get("payment_term")
    values = {
        **values,
        "charge_item": _normalize("charge_item", values.get("charge_item")),
        "currency": _currency(values.get("currency")),
        "payment_term": _normalize("payment_term", payment_term) or (_text(payment_term) or None),
    }
    return {
        "operation": operation,
        **{
            group: {field: values.get(field) for field in fields}
            for group, fields in OUTPUT_FIELDS.items()
        },
        "audit_trail": {"ai_reasoning": list(dict.fromkeys(audit))},
    }


def _posting_for(
    charge: ChargeCandidate, previous: dict, accounting_entity: str | None, aliases: tuple[str, ...],
    reasons: list[str], reasoning: list[str],
) -> tuple[str | None, str | None]:
    previous_entity = previous.get("accounting_entity")
    entity = _text(accounting_entity) or previous_entity
    same_entity = entity and previous_entity and _key(previous_entity) in {_key(name) for name in (entity, *aliases)}
    if entity and previous_entity and not same_entity:
        reasons.append("原账单的记账主体与当前记账主体不一致。")

    posting, conflict = _direction(charge.payer, charge.payee, entity, aliases)
    entity_key = _key(entity)
    entity_names = {_key(name) for name in (entity, *aliases)} - {""} if entity_key else set()
    parties = {_key(charge.issuer or previous.get("issuer")), _key(charge.recipient or previous.get("recipient"))} - {""}
    payment_parties = {_key(charge.payer), _key(charge.payee)} - {""}
    parties = {entity_key if party in entity_names else party for party in parties}
    payment_parties = {entity_key if party in entity_names else party for party in payment_parties}
    third_party = len(parties) == 2 and bool(payment_parties - parties)
    if third_party:
        reasons.append("原文收付款方与单据签发方、接收方不一致，需确认是否为代付或代收。")
        posting = None
        conflict = True
    previous_posting = _text(previous.get("posting_type")).upper()
    if previous_posting not in {"AR", "AP"}:
        previous_posting = None
    if not third_party and (conflict or (posting and previous_posting and posting != previous_posting)):
        reasons.append("收付款方向与主体或原账单记录不一致。")
    if not posting and not conflict and same_entity and previous_posting:
        posting = previous_posting
        reasoning.append("沿用原账单中同一主体的应收应付属性。")
    elif posting:
        reasoning.append(f"按 {entity} 的收付方向判断为 {posting}。")
    elif not conflict:
        reasons.append("记账主体或收付款方向无法确定。")
    return previous_entity or entity, previous_posting or posting


def _existing_patch(previous: dict, extracted: dict, changes: dict, reasons: list[str]) -> dict:
    previous_values = {field: _compare(field, previous.get(field)) for field in PATCH_FIELDS}
    target_values = {field: _compare(field, value) for field, value in changes.items()}
    for field in PATCH_FIELDS:
        previous_value = previous_values[field]
        reported_value = _compare(field, extracted.get(field))
        if field in changes:
            target_value = target_values[field]
            if reported_value not in (None, "", previous_value, target_value) and previous_value != target_value:
                reasons.append(f"原账单的 {field} 与材料所述原值不一致。")
        else:
            requires_consistency = field in {"amount", "currency", "payment_term"} or (
                field in {"charge_item", "issuer", "recipient"} and previous_value not in (None, "")
            )
            if requires_consistency and reported_value not in (None, "", previous_value):
                reasons.append(f"材料的 {field} 与原账单不同，缺少明确变更依据。")

    return {field: value for field, value in changes.items() if target_values[field] != previous_values[field]}


def _decide_charge(
    charge: ChargeCandidate, amount_issues: list[str], old_rows: list[dict],
    index: dict[tuple[str, tuple[Any, ...]], list[int]], ocr_keys: set,
    accounting_entity: str | None, aliases: tuple[str, ...],
) -> tuple[dict, tuple[int, dict] | None]:
    extracted = {field: getattr(charge, field) for field in EXTRACTED_FIELDS}
    reasons = [*charge.review_reasons, *amount_issues]
    reasoning = []
    original_index, match_note = _match(extracted, index)
    previous = old_rows[original_index] if original_index is not None else None
    if match_note:
        (reasoning if previous is not None else reasons).append(match_note)
    elif any(_ocr_match_key(key) in ocr_keys for key in _match_keys(extracted)):
        reasons.append("标识与已有账单疑似仅有 OCR 字符差异（0/O 或 1/I），请核对原文。")

    changes = _validated_changes(charge, reasons, previous)
    amendment = charge.is_amendment or bool(charge.changes)
    if amendment and not changes:
        reasons.append("材料提到修改账单，但未识别到明确且有依据的字段变更。")
    entity, posting = _posting_for(charge, previous or {}, accounting_entity, aliases, reasons, reasoning)

    patch = {}
    if previous is None:
        if amendment:
            reasons.append("材料要求变更已有账单，但未找到唯一的原账单。")
        if old_rows and not _match_keys(extracted):
            reasons.append("材料缺少可用于核对已有账单的匹配字段。")
        operation = "CREATE"
        values = {field: _normalize(field, value) for field, value in extracted.items()}
    else:
        values = dict(previous)
        patch = _existing_patch(previous, extracted, changes, reasons)
        if not reasons:
            values.update(patch)
            line_fields = ("quantity", "unit_price", "amount")
            if any(field in patch for field in line_fields) and _quantity_amount_mismatch(
                *(values.get(field) for field in line_fields)
            ):
                reasons.append("变更后的数量乘以单价与费用金额不一致。")
        operation = "UPDATE" if patch else "NO_CHANGE"
    values.update(accounting_entity=entity, posting_type=posting)

    if not _text(values.get("charge_item")):
        reasons.append("缺少费用名称。")
    if not _currency(values.get("currency")):
        reasons.append("缺少有效的 ISO 4217 币种。")
    if _money(values.get("amount")) is None:
        reasons.append("缺少有效的费用金额。")
    if reasons:
        operation = "PENDING_REVIEW"
        if previous is not None:
            values.update({field: previous.get(field) for field in patch})
    elif operation == "UPDATE":
        reasoning.extend(f"按原文将 {field} 从 {previous.get(field)} 更新为 {value}。" for field, value in patch.items())
    elif operation == "NO_CHANGE":
        reasoning.append("原账单中已具备材料所述的目标值。" if amendment else "材料与原账单一致。")
    else:
        reasoning.append("有效费用未匹配到已有账单。")
    approved_changes = changes if operation in {"UPDATE", "NO_CHANGE"} else {}
    update = (original_index, patch) if operation == "UPDATE" and original_index is not None else None
    return _record(operation, values, charge, [*reasons, *reasoning], approved_changes), update


def decide_bills(
    charges: list[ChargeCandidate],
    existing: list[dict],
    accounting_entity: str | None,
    aliases: tuple[str, ...] = (),
) -> list[dict]:
    """Prepare auditable ledger operations without changing the supplied records."""
    old_rows = [_existing_values(record) for record in existing]
    index: dict[tuple[str, tuple[Any, ...]], list[int]] = {}
    for position, old_row in enumerate(old_rows):
        for business_key in _match_keys(old_row):
            index.setdefault(business_key, []).append(position)
    ocr_keys = {_ocr_match_key(key) for key in index}
    charges = _merged_candidates(_without_document_summary_rows(charges), index)
    amount_issues = _amount_checks(charges)

    def decide(position: int, issues: list[str]):
        return _decide_charge(charges[position], issues, old_rows, index, ocr_keys, accounting_entity, aliases)

    records = []
    updates = {}
    for position, issues in amount_issues.items():
        record, update = decide(position, issues)
        records.append(record)
        if update is not None:
            updates[position] = update

    if updates:
        for position, issues in _updated_summary_issues(old_rows, updates).items():
            records[position], _ = decide(position, [*amount_issues[position], *issues])
    return records
