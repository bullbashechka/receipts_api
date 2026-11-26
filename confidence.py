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
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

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
    # Номер каждого символа в тексте без меток рукописи: по нему найденное в «выжатом» тексте
    # возвращается к месту в том, что видит человек.
    origin: list[int]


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
    return _Prepared("".join(chars), mask, list(range(len(chars))))


def _filtered(prepared: _Prepared, keep: Callable[[str, str, str], bool]) -> _Prepared:
    """Оставляет символы, для которых keep(предыдущий, символ, следующий) истинно, вместе с
    их признаками рукописного."""
    text = prepared.text
    chars: list[str] = []
    mask: list[bool] = []
    origin: list[int] = []
    for index, char in enumerate(text):
        before = text[index - 1] if index else ""
        after = text[index + 1] if index + 1 < len(text) else ""
        if keep(before, char, after):
            chars.append(char)
            mask.append(prepared.handwritten[index])
            origin.append(prepared.origin[index])
    return _Prepared("".join(chars), mask, origin)


# Пробелы между разрядами числа. Перенос строки и табуляция сюда не входят: luna6 пишет
# таблицу по ячейке на строку, и соседние ячейки («3», «468 000,00») склеились бы в одно число.
_DIGIT_GAP = " \u00a0\u202f\u2009"


def _squeeze_digit_gaps(prepared: _Prepared) -> _Prepared:
    """Убирает пробелы между цифрами внутри строки: «1 050,00» становится «1050,00». Серия
    пробелов убирается целиком, если с обеих сторон от неё цифры."""
    text = prepared.text
    keep: list[bool] = []
    for index, char in enumerate(text):
        if char not in _DIGIT_GAP:
            keep.append(True)
            continue
        left = index - 1
        while left >= 0 and text[left] in _DIGIT_GAP:
            left -= 1
        right = index + 1
        while right < len(text) and text[right] in _DIGIT_GAP:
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
    origin = [o for o, flag in zip(prepared.origin, keep, strict=True) if flag]
    return _Prepared("".join(chars), mask, origin)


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


# Месяц словом в родительном падеже: «12» декабря 2025 (доверенность на бланке З-2).
_MONTHS_GENITIVE = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)


def _date_patterns(value: str) -> list[re.Pattern[str]]:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return []
    day, month, year = f"{moment.day:02d}", f"{moment.month:02d}", moment.year
    short = f"{year % 100:02d}"
    century = f"{year // 100:02d}"
    forms = (
        rf"{day}[.\-/]{month}[.\-/]{year}",
        rf"{day}[.\-/]{month}[.\-/]{short}",
        rf"{year}-{month}-{day}",
    )
    patterns = [re.compile(rf"(?<!\d){form}(?!\d)") for form in forms]
    # «12» декабря 20 25: на бланке век напечатан, а последние цифры года вписаны отдельно.
    in_words = (
        rf"(?<!\d)«?\s*0?{moment.day}\s*»?\s*{_MONTHS_GENITIVE[moment.month - 1]}"
        rf"\s+(?:{century}\s*)?{short}(?!\d)"
    )
    patterns.append(re.compile(in_words, re.IGNORECASE))
    return patterns


def _time_pattern(value: str) -> re.Pattern[str] | None:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return re.compile(rf"(?<!\d)0?{moment.hour}:{moment.minute:02d}(?!\d)")


def _bin_pattern(value: str) -> re.Pattern[str]:
    digits = re.escape(re.sub(r"\D", "", value))
    return re.compile(rf"(?<!\d){digits}(?!\d)")


def _number_pattern(value: str) -> re.Pattern[str]:
    letters = re.sub(r"\s+", "", value)
    needle = r"\s*".join(re.escape(char) for char in letters)
    return re.compile(
        rf"(?<![0-9A-Za-zА-Яа-я]){needle}(?![0-9A-Za-zА-Яа-я])", re.IGNORECASE
    )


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
        return _positions(_bin_pattern(value), squeezed)

    if kind == "number":
        return _positions(_number_pattern(value), prepared)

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


# --- где значение лежит в тексте (подсветка во вкладке «Текст OCR», PRD §6.11) ---

_MAX_SPANS = 20
_MAX_MATCHES = 500
# Коды, значение которых это не текст со страницы (перечисление, ставка): в тексте не ищутся.
_NOT_TEXT_CODES = {"payment_method", "vat_rate", "category_id"}
_MIN_TEXT_LENGTH = 3


def _spans(pattern: re.Pattern[str], prepared: _Prepared) -> list[tuple[int, int]]:
    return [
        (prepared.origin[match.start()], prepared.origin[match.end() - 1] + 1)
        for match in pattern.finditer(prepared.text)
        if match.end() > match.start()
    ]


def find_spans(kind: str | None, value: str, text: str) -> list[tuple[int, int]]:
    """Где значение встречается в тексте страницы: пары (начало, конец) в тексте без меток
    рукописи, по порядку. Те же правила нормализации, что у уверенности (деньги без
    пробелов между разрядами, даты в обычных записях). kind `text` ищет слова названия
    через любые пробелы и без учёта регистра. Не больше 20 мест."""
    prepared = _strip_marks(text)
    squeezed = _squeeze_digit_gaps(prepared)
    spans: list[tuple[int, int]] = []

    if kind in ("money", "quantity"):
        pattern = _amount_pattern(value)
        spans = [] if pattern is None else _spans(pattern, squeezed)
    elif kind == "bin":
        spans = _spans(_bin_pattern(value), squeezed)
    elif kind == "number":
        spans = _spans(_number_pattern(value), prepared)
    elif kind in ("date", "datetime"):
        for pattern in _date_patterns(value):
            spans += _spans(pattern, prepared)
        if kind == "datetime":
            clock = _time_pattern(value)
            if clock is not None:
                spans += _spans(clock, prepared)
    elif kind == "text":
        words = value.split()
        if words:
            pattern = re.compile(
                r"\s+".join(re.escape(word) for word in words), re.IGNORECASE
            )
            spans = _spans(pattern, prepared)

    return sorted(set(spans))[:_MAX_SPANS]


def locate_values(
    doc_type: str,
    header: Mapping[str, Any],
    lines: Sequence[tuple[int, Mapping[str, Any]]],
    pages: Sequence[tuple[int, str]],
) -> list[dict[str, Any]]:
    """Места текста, где лежат текущие значения полей шапки и строк. header: код -> значение,
    lines: (id строки, код -> значение), pages: (номер страницы, текст без меток).
    Каждое место: scope (header или line), line_id, code, page_number, start, end."""
    if doc_type not in _BIN_CODES:
        return []

    found: list[dict[str, Any]] = []

    def search(
        scope: str, line_id: int | None, code: str, kind: str | None, value: Any
    ) -> None:
        if value is None or value == "" or isinstance(value, bool):
            return
        if kind is None:
            if not isinstance(value, str) or code in _NOT_TEXT_CODES:
                return
            if len(value.strip()) < _MIN_TEXT_LENGTH:
                return
            kind = "text"
        for page_number, text in pages:
            for start, end in find_spans(kind, str(value), text):
                found.append(
                    {
                        "scope": scope,
                        "line_id": line_id,
                        "code": code,
                        "page_number": page_number,
                        "start": start,
                        "end": end,
                    }
                )

    for code, value in header.items():
        search("header", None, code, header_kind(doc_type, code), value)
    for line_id, values in lines:
        for code, value in values.items():
            search("line", line_id, code, line_kind(doc_type, code), value)

    return found[:_MAX_MATCHES]
