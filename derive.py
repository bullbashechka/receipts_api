"""Значения, которые система вычисляет сама (источник computed). Отклонение от PRD §6.7
«система не подставляет значения», записанное в TASKS.md (задача 2.3).

- Итог чека: сумма строк минус скидка на чек. Уверенность 0,5: поле подсвечивается как
  сомнительное («сверьте с итогом на чеке»), но подтверждение не блокирует.
- Итоги З-2 по графам 5, 6, 8, 9: строки «Итого» на бланке может не быть. Уверенность 1,0.
- Ставка НДС строки З-2 по сумме НДС и сумме с НДС (прочерк в графе 9 это «без НДС»).
- Признак З-2 «цена включает НДС» по большинству строк.

Вычисляется только то, что пусто или уже было вычислено: введённое и распознанное не
трогается. Если вычислить нечего (в строке нет нужного значения), устаревшее вычисленное
значение убирается. Чистая логика без SQL: результат записывает review.py.
"""

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from checks import MONEY_TOLERANCE, Z2_TOTALS, Snapshot, snapshot_of
from documents import (
    HEADER_MODELS,
    SOURCE_COMPUTED,
    CurrentLine,
    LineRecord,
    active_vat_rates,
)
from models import VatRateOut

RECEIPT_TOTAL_CONFIDENCE = 0.5
COMPUTED_CONFIDENCE = 1.0

# Ставка строки З-2 приводится к ставке справочника, если расходится не больше чем на это.
VAT_RATE_SNAP = Decimal("0.5")


@dataclass(frozen=True)
class Derived:
    fields: dict[str, Any]  # шапка целиком, как для documents.fields
    line_updates: list[tuple[int, int, LineRecord]]  # (id строки, позиция, значения)
    changed: bool


def _json_value(doc_type: str, code: str, value: Any) -> Any:
    """Значение в виде для documents.fields. None, если схема поля его не принимает
    (отрицательная сумма, число не влезает в колонку): тогда вычислять нечего."""
    try:
        model = HEADER_MODELS[doc_type].model_validate({code: value})
    except ValidationError:
        return None
    return model.model_dump(mode="json")[code]


def _put(
    doc_type: str,
    fields: dict[str, Any],
    code: str,
    value: Any,
    confidence: float,
) -> None:
    item = fields.get(code)
    if (
        item is not None
        and item.get("value") is not None
        and item.get("source") != SOURCE_COMPUTED
    ):
        return

    json_value = None if value is None else _json_value(doc_type, code, value)

    if json_value is None:
        fields.pop(code, None)
    else:
        fields[code] = {
            "value": json_value,
            "confidence": confidence,
            "source": SOURCE_COMPUTED,
        }


def _sum_if_complete(values: Sequence[Decimal | None]) -> Decimal | None:
    present = [value for value in values if value is not None]
    if not values or len(present) != len(values):
        return None
    return sum(present, Decimal(0))


def _derive_receipt(snapshot: Snapshot, fields: dict[str, Any]) -> None:
    lines_sum = _sum_if_complete([line.get("amount") for line in snapshot.lines])
    total = None
    if lines_sum is not None:
        total = lines_sum - (snapshot.header.get("discount") or Decimal(0))

    _put("receipt", fields, "total", total, RECEIPT_TOTAL_CONFIDENCE)


def _prices_include_vat(snapshot: Snapshot) -> bool | None:
    """По большинству строк: цена × количество равно сумме с НДС (цена с НДС) или разности
    граф 8 и 9 (без НДС). Не сошлось ни то ни другое: считается, что цена с НДС, а
    арифметику строк проверка не пропустит (PRD §5.2)."""
    evaluable = 0
    with_vat = 0
    without_vat = 0

    for line in snapshot.lines:
        quantity, price = line.get("qty_released"), line.get("price")
        amount = line.get("amount_with_vat")
        if quantity is None or price is None or amount is None:
            continue

        evaluable += 1
        expected = quantity * price
        if abs(amount - expected) <= MONEY_TOLERANCE:
            with_vat += 1
        vat = line.get("vat_amount")
        if vat is not None and abs(amount - vat - expected) <= MONEY_TOLERANCE:
            without_vat += 1

    if not evaluable:
        return None
    # Цена без НДС только если так сходится большинство строк, а с НДС не сходится.
    return with_vat * 2 > evaluable or without_vat * 2 <= evaluable


def _derive_z2_header(snapshot: Snapshot, fields: dict[str, Any]) -> None:
    _put(
        "z2",
        fields,
        "prices_include_vat",
        _prices_include_vat(snapshot),
        COMPUTED_CONFIDENCE,
    )

    for total_code, line_code, _column, _tolerance, _is_money in Z2_TOTALS:
        total = _sum_if_complete([line.get(line_code) for line in snapshot.lines])
        _put("z2", fields, total_code, total, COMPUTED_CONFIDENCE)


def _vat_rate_code(
    amount: Decimal | None,
    vat_amount: Decimal | None,
    active: Sequence[VatRateOut],
    known_codes: set[str],
) -> str | None:
    """Прочерк в графе 9 это «без НДС», явный ноль это «0%», иначе ставка считается как
    НДС / (сумма с НДС − НДС) и приводится к ближайшей действующей на дату документа."""
    if vat_amount is None:
        return "novat" if "novat" in known_codes else None
    if vat_amount == 0:
        return "vat0" if "vat0" in known_codes else None
    if amount is None or amount <= vat_amount:
        return None

    percent = vat_amount / (amount - vat_amount) * 100
    candidates = [rate for rate in active if rate.percent]
    best = min(
        candidates,
        key=lambda rate: abs(rate.percent - percent),  # type: ignore[operator]
        default=None,
    )
    if best is not None and abs(best.percent - percent) <= VAT_RATE_SNAP:  # type: ignore[operator]
        return best.code
    return None


def _derive_z2_lines(
    snapshot: Snapshot, lines: Sequence[CurrentLine], rates: Sequence[VatRateOut]
) -> list[tuple[int, int, LineRecord]]:
    on_date = snapshot.document_date
    active = active_vat_rates(rates, on_date) if on_date is not None else []
    known = {rate.code for rate in rates}
    updates = []

    for view, current in zip(snapshot.lines, lines, strict=True):
        entered = (
            current.columns.get("vat_rate") is not None
            and current.sources.get("vat_rate") != SOURCE_COMPUTED
        )
        if entered:
            continue

        code = _vat_rate_code(
            view.get("amount_with_vat"), view.get("vat_amount"), active, known
        )
        if code == current.columns.get("vat_rate"):
            continue

        columns = {**current.columns, "vat_rate": code}
        confidence = dict(current.confidence)
        sources = dict(current.sources)
        if code is None:
            confidence.pop("vat_rate", None)
            sources.pop("vat_rate", None)
        else:
            confidence["vat_rate"] = COMPUTED_CONFIDENCE
            sources["vat_rate"] = SOURCE_COMPUTED

        updates.append(
            (current.id, current.position, LineRecord(columns, confidence, sources))
        )

    return updates


def derive(
    doc_type: str,
    stored_fields: Mapping[str, Any],
    lines: Sequence[CurrentLine],
    rates: Sequence[VatRateOut],
) -> Derived:
    snapshot = snapshot_of(doc_type, stored_fields, list(lines))
    fields = copy.deepcopy(dict(stored_fields))
    line_updates: list[tuple[int, int, LineRecord]] = []

    if doc_type == "receipt":
        _derive_receipt(snapshot, fields)
    else:
        _derive_z2_header(snapshot, fields)
        line_updates = _derive_z2_lines(snapshot, lines, rates)

    return Derived(
        fields=fields,
        line_updates=line_updates,
        changed=fields != dict(stored_fields) or bool(line_updates),
    )
