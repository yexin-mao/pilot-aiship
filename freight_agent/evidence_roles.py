"""Check which field or party role a source quotation actually supports."""

import json
import re
import unicodedata

from .billing import CHARGE_ALIASES, QUOTED_AMOUNT_RE, _currency, _key, _money, amount_in_quote
from .models import ChargeCandidate, SourceBlock


_NUMBER_LABEL = re.compile(
    r"(?P<unit_price>\b(?:unit\s*(?:price|rate)|rate|unitprice)\b|单价|费率)"
    r"|(?P<quantity>\b(?:qty\.?|quantity|units?)\b|数量|件数)"
    r"|(?P<subtotal>\bsub\s*total\b|小计|未税合计)"
    r"|(?P<tax>\b(?:(?:sales|total)\s+)?(?:tax|vat|gst)\b|税费合计|税额)"
    r"|(?P<amount>\b(?:(?:line|item|charge|fee)\s*(?:amount|total)|amount|debit|credit)\b|明细金额|行金额|费用金额|金额|应收金额|应付金额)"
    r"|(?P<total>\b(?:grand\s*total|invoice\s*total|total\s+amount|total(?:\s+charges(?:\s+to\s+be\s+paid)?)?|amount\s+due)\b"
    r"|应付总额|费用合计|价税合计|总金额|总计|合计)",
    re.IGNORECASE,
)
_NUMBER_PADDING = re.compile(r"(?:\s|[\"'=：:（）()$€£¥]|\b[A-Z]{3}\b|人民币|美元|港币|欧元)*", re.IGNORECASE)
_ROW_LOCATION = re.compile(r"(.*)第\s*(\d+)\s*行$")
_COLUMN_ID = re.compile(r"^([A-Z]+):\s*(.*)$", re.DOTALL)
_MONEY_UNIT = r"[A-Z]{3}|[$€£¥]|人民币|美元|港币|欧元"
_PARTY_LABELS = {
    "payer": r"payer|paid\s+by|payment\s+from|付款方|付款人|支付方",
    "payee": r"payee|paid\s+to|payment\s+to|beneficiary|收款方|收款人|收款账户户名|受益人",
}


def _compact(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


def _canonical_fee(text: str) -> str:
    key = _key(text)
    return _key(CHARGE_ALIASES.get(key, key))


def _fee_on_line(fee: str | None, line: str) -> bool:
    if not fee:
        return False
    canonical = _canonical_fee(fee)
    if any(_canonical_fee(cell) == canonical for cell in _cells(line).values()):
        return True
    text = _compact(line)
    for name in re.finditer(_party_pattern(fee), text, re.IGNORECASE):
        suffix = text[name.end():].lstrip(" :|")
        if not suffix or _NUMBER_LABEL.match(suffix) or QUOTED_AMOUNT_RE.match(suffix):
            return True
        if any(_currency_next_to_number(suffix, number) and number.start() <= 5
               for number in QUOTED_AMOUNT_RE.finditer(suffix)):
            return True
    return False


def _source_lines(source: SourceBlock, quote: str) -> list[tuple[int, str]]:
    needle = _compact(quote)
    # Preserve original column separators while locating each cited source line.
    cited_lines = [_compact(line) for line in quote.splitlines() if line.strip()]
    return [
        (index, unicodedata.normalize("NFKC", line))
        for index, line in enumerate(source.text.splitlines())
        if (compact := _compact(line)) and (needle in compact or any(part in compact for part in cited_lines))
    ]


def _label_role(label: str, suffix: str, prefix: str) -> str:
    role = label
    if label == "amount" and re.match(r"\s+due\b", suffix, re.IGNORECASE):
        role = "total"
    if role == "total" and re.search(r"(?:packages?|weight|pieces?|containers?)\s*$", prefix, re.IGNORECASE):
        return "non_fee_total"
    return role


def _numbers_by_label(line: str) -> dict[int, str]:
    labels = list(_NUMBER_LABEL.finditer(line))
    amounts = {}
    for number in QUOTED_AMOUNT_RE.finditer(line):
        label = next((match for match in reversed(labels) if match.end() <= number.start()), None)
        if label and _NUMBER_PADDING.fullmatch(line[label.end():number.start()]):
            amounts[number.start()] = _label_role(label.lastgroup, line[label.end():number.start()], line[:label.start()])
    return amounts


def _currency_next_to_number(line: str, number: re.Match) -> set[str]:
    before = re.search(rf"(?<![A-Za-z])({_MONEY_UNIT})\s*$", line[:number.start()])
    after = re.match(rf"\s*({_MONEY_UNIT})(?![A-Za-z])", line[number.end():])
    return {currency for match in (before, after) if match
            and (currency := match[1] if match[1] in "$€£¥" else _currency(match[1]))}


def currency_in_quote(code: str, quote: str) -> bool:
    quote = quote.upper()
    return any(code in _currency_next_to_number(quote, amount) for amount in QUOTED_AMOUNT_RE.finditer(quote))


def _cells(row: str) -> dict[int | str, str]:
    if "\t" in row:
        # Excel marks actual column letters, so sparse rows retain their positions.
        values = row.split("\t")
        labeled = [_COLUMN_ID.fullmatch(cell.strip()) for cell in values]
        if all(labeled):
            return {cell[1]: cell[2] for cell in labeled}
    else:
        values = row.split("|") if "|" in row else re.split(r" {2,}", row.strip())
    return dict(enumerate(values))


def _column_roles(row: str) -> dict[int | str, str]:
    fields = {}
    for column, label in _cells(row).items():
        if match := _NUMBER_LABEL.fullmatch(label.strip().removesuffix("(+)").removesuffix("(-)")):
            fields[column] = match.lastgroup
    return fields


def _header_rows(source: SourceBlock, line_number: int, sources: list[SourceBlock]):
    within_block = reversed(source.text.splitlines()[:line_number])
    yield from within_block
    location = _ROW_LOCATION.fullmatch(source.location or "")
    if location is None:
        return
    preceding = []
    for block in sources:
        if block.source != source.source:
            continue
        previous = _ROW_LOCATION.fullmatch(block.location or "")
        if previous and previous[1] == location[1] and int(previous[2]) < int(location[2]):
            preceding.append((int(previous[2]), block.text))
    yield from (text for _, text in sorted(preceding, reverse=True))


def _numbers_in_columns(line: str, headers, field: str):
    cells = _cells(line)
    if len(cells) < 2:
        return None
    for header in headers:
        roles = _column_roles(header)
        header_cells = _cells(header)
        if roles and len(header_cells) >= len(cells) and cells.keys() <= header_cells.keys():
            return {
                _money(match.group())
                for key, cell in cells.items() if roles.get(key) == field
                for match in QUOTED_AMOUNT_RE.finditer(cell)
            }
    return None


def _gateway_fee_amount(source: SourceBlock, quote: str, charge: ChargeCandidate, value):
    if not source.text.lstrip().startswith("{"):
        return None
    try:
        record = json.loads(source.text)
    except ValueError:
        return None
    rows = record.get("chargeList")
    if not isinstance(rows, list):
        return None
    needle = _compact(quote)
    for row in rows:
        if not isinstance(row, dict) or not isinstance(name := row.get("chargeItem"), str):
            continue
        row_text = _compact(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
        if (_canonical_fee(name) == _canonical_fee(charge.charge_item or "")
                and _money(row.get("amount")) == value and (needle in row_text or row_text in needle)):
            return True
    return False


def _unlabeled_fee_line(line: str, number: re.Match, fee: str | None) -> bool:
    if _currency_next_to_number(line, number):
        return True
    return bool(fee and re.fullmatch(
        rf"{re.escape(_compact(fee))}\s*[:=]?\s+{re.escape(number.group())}\s*[.]?", _compact(line), re.IGNORECASE,
    ))


def supports_number(field: str, value: str, quote: str, source: SourceBlock,
                    sources: list[SourceBlock], charge: ChargeCandidate) -> bool:
    expected = _money(value)
    if expected is None or not amount_in_quote(value, quote):
        return False
    if field == "amount" and (supported := _gateway_fee_amount(source, quote, charge, expected)) is not None:
        return supported
    for number, line in _source_lines(source, quote):
        mentions = list(QUOTED_AMOUNT_RE.finditer(line))
        labels = _numbers_by_label(line)
        if field == "amount" and charge.charge_item and not _fee_on_line(charge.charge_item, line):
            continue
        if any(labels.get(match.start()) == field and _money(match.group()) == expected for match in mentions):
            return True
        columns = _numbers_in_columns(line, _header_rows(source, number, sources), field)
        if columns is not None:
            if expected in columns:
                return True
            continue
        if (field == "amount" and not labels and len(mentions) == 1 and _money(mentions[0].group()) == expected
                and _unlabeled_fee_line(line, mentions[0], charge.charge_item)):
            return True
    return False


def _party_pattern(name: str) -> str:
    pattern = re.escape(_compact(name))
    return rf"(?<![a-z0-9]){pattern}(?![a-z0-9])"


def _named_transfer(payer: str, payee: str, line: str) -> bool:
    return any(re.search(pattern, line, re.IGNORECASE) for pattern in (
        rf"{payer}\s+(?:(?:shall|must|will|to)\s+)?(?:pays?|paid|remit(?:s|ted)?)\s+"
        rf"(?:to\s+)?{payee}",
        rf"{payer}\s+(?:(?:shall|must|will|to)\s+)?(?:pays?|paid|remit(?:s|ted)?)\s+"
        rf"(?:[A-Z]{{3}}|[$€£¥])\s*[\d.,]+\s+to\s+{payee}",
        rf"(?:paid|payment)\s+by\s+{payer}\s+to\s+{payee}",
        rf"{payee}\s+receives?\s+(?:payment\s+)?from\s+{payer}",
        rf"{payer}\s*(?:应|须|应当)?\s*(?:向|给)\s*{payee}\s*(?:付款|支付|结算)",
        rf"{payer}\s*(?:付给|支付给|付款给|支付至|付款至|转账给)\s*{payee}",
    ))


def supports_party_role(field: str, value: str, quote: str, source: SourceBlock, charge: ChargeCandidate) -> bool:
    party = _party_pattern(value)
    if not re.search(party, _compact(quote), re.IGNORECASE):
        return False
    lines = [_compact(line) for _, line in _source_lines(source, quote)]
    if charge.payer and charge.payee:
        payer, payee = _party_pattern(charge.payer), _party_pattern(charge.payee)
        if any(_named_transfer(payee, payer, _compact(line)) for line in source.text.splitlines()):
            return False
        if any(_named_transfer(payer, payee, line) for line in lines):
            return True
    label = _PARTY_LABELS[field]
    return any(re.search(rf"(?<![a-z])(?:{label})[\"']?\s*[:=]\s*[\"']?{party}", line, re.IGNORECASE) for line in lines)
