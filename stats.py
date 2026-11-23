"""Расходы по категориям (PRD §6.14 с решениями этапа 2). Чистая логика без SQL: строки
для расчёта читает db.fetch_document_stats.

- Скидка на весь чек раскладывается по позициям пропорционально их суммам, чтобы каждая
  категория показывала реально потраченное, а сумма сходилась с итогом чека. Копейки
  делятся методом наибольшего остатка, поэтому ни одна не теряется. В Excel скидка остаётся
  как на бумаге: там нужна копия чека, а не расчёт.
- Чек без позиций (или без сумм в них) идёт в «Без категории» целым итогом: деньги
  потрачены, хотя на что, неизвестно.
"""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import ROUND_DOWN, Decimal
from typing import Any

from models import Stat

_CENT = Decimal("0.01")


def allocate_discount(amounts: Sequence[Decimal], discount: Decimal) -> list[Decimal]:
    """Суммы позиций после вычета доли скидки. Скидка больше суммы позиций обнуляет их,
    но не делает отрицательными."""
    total = sum(amounts, Decimal(0))
    if discount <= 0 or total <= 0:
        return list(amounts)

    discount = min(discount, total)
    shares = [discount * amount / total for amount in amounts]
    parts = [share.quantize(_CENT, rounding=ROUND_DOWN) for share in shares]

    # Недостающие копейки получают позиции с наибольшей отброшенной дробной частью.
    missing_cents = int((discount - sum(parts, Decimal(0))) / _CENT)
    by_remainder = sorted(
        range(len(parts)), key=lambda i: shares[i] - parts[i], reverse=True
    )
    for index in by_remainder[:missing_cents]:
        parts[index] += _CENT

    return [amount - part for amount, part in zip(amounts, parts, strict=True)]


def aggregate_expenses(rows: Sequence[Mapping[str, Any]]) -> list[Stat]:
    """Расходы по категориям из строк «документ × позиция» (по порядку документов).

    Поля строки: document_id, total, discount (скидка на чек), amount (сумма позиции или
    None, если у документа нет позиций с суммой), category_name (или None)."""
    by_document: dict[int, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        by_document[row["document_id"]].append(row)

    totals: dict[str | None, Decimal] = defaultdict(Decimal)
    counts: dict[str | None, int] = defaultdict(int)

    for document_rows in by_document.values():
        lines = [row for row in document_rows if row["amount"] is not None]

        if not lines:
            total = document_rows[0]["total"]
            if total is not None:
                totals[None] += total
                counts[None] += 0
            continue

        discount = document_rows[0]["discount"] or Decimal(0)
        amounts = allocate_discount([row["amount"] for row in lines], discount)
        for row, amount in zip(lines, amounts, strict=True):
            totals[row["category_name"]] += amount
            counts[row["category_name"]] += 1

    ordered = sorted(totals, key=lambda name: (-totals[name], name is None, name or ""))
    return [
        Stat(category_name=name, total_expenses=totals[name], items_count=counts[name])
        for name in ordered
    ]
