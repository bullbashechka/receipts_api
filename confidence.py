"""Уверенность извлечённого поля (PRD §6.9).

Уверенность равна минимуму из следующих величин:
- оценки модели разбора (0,5 для резервного разбора);
- 0,7, если текст страницы получен резервным OCR (Tesseract);
- 0,6, если значение числового поля, даты, БИН/ИИН или номера не найдено в тексте OCR после
  нормализации (защита от значений, которые модель выдумала);
- 0,6, если значение найдено только внутри рукописных фрагментов (метки ⟦…⟧ от luna6):
  рукописное читается хуже всего, а арифметика ловит не всё.

Правило 0,4 для поля из непройденной проверки применяется в review.py, когда проверки
посчитаны. Значение из QR и правка пользователя получают 1,0 в других местах.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from handwriting import CLOSE, OPEN

TESSERACT_CONFIDENCE = 0.7
NOT_FOUND_CONFIDENCE = 0.6
HANDWRITTEN_CONFIDENCE = 0.6

ENGINE_TESSERACT = "tesseract"

_MONEY_CODES = {
    "receipt": {"total", "vat_total", "discount"},
    "z2": {"total_amount_with_vat", "total_vat"},
}
_NUMBER_CODES = {
    "receipt": {"rnm", "znm", "fiscal_sign", "receipt_number"},
    "z2": {"doc_number", "ttn_number", "poa_number"},
}
_QUANTITY_CODES = {
    "receipt": set(),
    "z2": {"total_qty_to_release", "total_qty_released"},
}
_DATE_CODES = {"receipt": set(), "z2": {"doc_date", "ttn_date", "poa_date"}}
_BIN_CODES = {"receipt": {"seller_bin"}, "z2": {"org_bin"}}

_LINE_KINDS = {
    "receipt": {
        "quantity": "quantity",
        "price": "money",
        "amount": "money",
        "discount": "money",
        "vat_amount": "money",
    },
    "z2": {
        "qty_to_release": "quantity",
        "qty_released": "quantity",
        "price": "money",
        "amount_with_vat": "money",
        "vat_amount": "money",
        "nomenclature_number": "number",
    },
}


def header_kind(doc_type: str, code: str) -> str | None:
    """Вид поля шапки для поиска в тексте: money, quantity, date, datetime, bin, number или
    None (название, перечисление: в тексте не ищется)."""
    if code == "issued_at":
        return "datetime"
    if code in _BIN_CODES[doc_type]:
        return "bin"
    if code in _MONEY_CODES[doc_type]:
        return "money"
    if code in _QUANTITY_CODES[doc_type]:
        return "quantity"
    if code in _DATE_CODES[doc_type]:
        return "date"
    if code in _NUMBER_CODES[doc_type]:
        return "number"
    return None


def line_kind(doc_type: str, code: str) -> str | None:
    return _LINE_KINDS[doc_type].get(code)


@dataclass(frozen=True)
class Page:
    """Текст страницы (с метками рукописи) и движок, который её прочитал."""

    text: str
    engine: str


@dataclass(frozen=True)
class _Prepared:
    """Текст страницы без меток, с признаком «рукописное» по каждому символу."""

    text: str
    handwritten: list[bool]


def _strip_marks(text: str) -> _Prepared:
    chars: list[str] = []
    mask: list[bool] = []
    inside = False
    for char in text:
        if char == OPEN:
            inside = True
        elif char == CLOSE:
            inside = False
        else:
            chars.append(char)
            mask.append(inside)
    return _Prepared("".join(chars), mask)


def _filtered(prepared: _Prepared, keep: Callable[[str, str, str], bool]) -> _Prepared:
    """Оставляет символы, для которых keep(предыдущий, символ, следующий) истинно, вместе с
    их признаками рукописного."""
    text = prepared.text
    chars: list[str] = []
    mask: list[bool] = []
    for index, char in enumerate(text):
        before = text[index - 1] if index else ""
        after = text[index + 1] if index + 1 < len(text) else ""
        if keep(before, char, after):
            chars.append(char)
            mask.append(prepared.handwritten[index])
    return _Prepared("".join(chars), mask)


def _squeeze_digit_gaps(prepared: _Prepared) -> _Prepared:
    """Убирает пробелы между цифрами: «1 050,00» становится «1050,00». Идёт в два прохода:
    пробел между разрядами тоже мог бы оказаться соседом другого пробела."""
    text = prepared.text
    keep: list[bool] = []
    for index, char in enumerate(text):
        if not char.isspace():
            keep.append(True)
            continue
        left = index - 1
        while left >= 0 and text[left].isspace():
            left -= 1
        right = index + 1
        while right < len(text) and text[right].isspace():
            right += 1
        between_digits = (
            left >= 0
            and right < len(text)
            and text[left].isdigit()
            and text[right].isdigit()
        )
        keep.append(not between_digits)

    chars = [c for c, flag in zip(text, keep, strict=True) if flag]
    mask = [m for m, flag in zip(prepared.handwritten, keep, strict=True) if flag]
    return _Prepared("".join(chars), mask)


def _amount_pattern(value: str) -> re.Pattern[str] | None:
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return None

    whole, _, fraction = format(abs(amount), "f").partition(".")
    fraction = fraction.rstrip("0")
    start = r"(?<![\d.,])" + re.escape(whole)

    if fraction:
        return re.compile(start + r"[.,]" + re.escape(fraction) + r"0*(?!\d)")
    return re.compile(start + r"(?:[.,]0{1,3})?(?!\d|[.,]\d)")


def _date_patterns(value: str) -> list[re.Pattern[str]]:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return []
    day, month, year = f"{moment.day:02d}", f"{moment.month:02d}", moment.year
    short = f"{year % 100:02d}"
    forms = (
        rf"{day}[.\-/]{month}[.\-/]{year}",
        rf"{day}[.\-/]{month}[.\-/]{short}",
        rf"{year}-{month}-{day}",
    )
    return [re.compile(rf"(?<!\d){form}(?!\d)") for form in forms]


def _time_pattern(value: str) -> re.Pattern[str] | None:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return re.compile(rf"(?<!\d)0?{moment.hour}:{moment.minute:02d}(?!\d)")


def _positions(pattern: re.Pattern[str], prepared: _Prepared) -> list[bool]:
    """Для каждого вхождения: оно в рукописном фрагменте?"""
    return [
        prepared.handwritten[match.start()] for match in pattern.finditer(prepared.text)
    ]


def _found_on_page(kind: str, value: str, page: Page) -> list[bool] | None:
    """Вхождения значения на странице (каждое с признаком «рукописное»). None, если для этого
    вида поиск невозможен."""
    prepared = _strip_marks(page.text)
    squeezed = _squeeze_digit_gaps(prepared)

    if kind in ("money", "quantity"):
        pattern = _amount_pattern(value)
        return None if pattern is None else _positions(pattern, squeezed)

    if kind == "bin":
        digits = re.escape(re.sub(r"\D", "", value))
        return _positions(re.compile(rf"(?<!\d){digits}(?!\d)"), squeezed)

    if kind == "number":
        letters = re.sub(r"\s+", "", value)
        needle = r"\s*".join(re.escape(char) for char in letters)
        pattern = re.compile(
            rf"(?<![0-9A-Za-zА-Яа-я]){needle}(?![0-9A-Za-zА-Яа-я])", re.IGNORECASE
        )
        return _positions(pattern, prepared)

    if kind in ("date", "datetime"):
        patterns = _date_patterns(value)
        if not patterns:
            return None
        clock = _time_pattern(value) if kind == "datetime" else None
        if clock is not None and not clock.search(prepared.text):
            return []
        hits: list[bool] = []
        for pattern in patterns:
            hits += _positions(pattern, prepared)
        return hits

    return None


def field_confidence(
    *, value: str, kind: str | None, model: float, pages: Sequence[Page]
) -> float:
    """Уверенность поля с извлечённым значением `value` (строка в нормальном виде)."""
    result = model

    matched_engines: list[str] = []
    printed_somewhere = False
    searched = False

    if kind is not None:
        for page in pages:
            hits = _found_on_page(kind, value, page)
            if hits is None:
                continue
            searched = True
            if hits:
                matched_engines.append(page.engine)
                if not all(hits):
                    printed_somewhere = True

    if searched and not matched_engines:
        result = min(result, NOT_FOUND_CONFIDENCE)
    elif searched and not printed_somewhere:
        result = min(result, HANDWRITTEN_CONFIDENCE)

    # Какой движок прочитал страницу с этим значением; если значения нет нигде или оно не
    # ищется, считаются все страницы.
    engines = matched_engines or [page.engine for page in pages]
    if engines and all(engine == ENGINE_TESSERACT for engine in engines):
        result = min(result, TESSERACT_CONFIDENCE)

    return result
