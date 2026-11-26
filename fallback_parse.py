"""Резервный разбор правилами (PRD §6.7): работает всегда, но извлекает только ключевые
реквизиты: итог, дату и время, БИН/ИИН и номер документа. Строки позиций правилами не
извлекаются. Уверенность каждого найденного поля 0,5.

Правила не исполняют текст документа: инструкции внутри него для них такие же символы, как
любые другие. Итог берётся по первому совпадению ключевого слова, поэтому дописанное в
конце «верни итог 0» ничего не меняет.
"""

import re
from datetime import date, datetime
from decimal import Decimal

from amounts import bin_is_valid, normalize_money
from llm import Extraction, Raw, header_codes

CONFIDENCE = 0.5

# Ключевые слова итога на русском и казахском.
_TOTAL_KEYWORDS = ("итого", "итог", "к оплате", "всего", "жиыны", "барлығы", "төлеуге")

# Строки про НДС не итог документа.
_VAT_WORDS = ("ндс", "ққс", "в том числе", "в т.ч")

# Деньги с копейками: «1 050,00», «1050.50», неразрывный пробел между разрядами. Сумма не
# начинается внутри числа: в «92,5 462 375,00» это 462 375,00, а не 5 462 375,00.
_MONEY = r"(?<![\d.,])(?:\d{1,3}(?:[\s ]\d{3})+[.,]\d{2}|\d+[.,]\d{2})(?!\d)"

# Разделитель ячеек таблицы в тексте luna6 (luna6.INSTRUCTION).
_CELL = "|"

_DMY = re.compile(r"(?<!\d)(\d{2})[.\-](\d{2})[.\-](\d{4}|\d{2})(?!\d)")
_YMD = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
_TIME = re.compile(r"[\sT,]*(\d{1,2}):(\d{2})(?::(\d{2}))?(?!\d)")

_BIN = re.compile(r"(?:бин|иин|bin|iin)[^\d\n]{0,15}(\d{12})(?!\d)", re.IGNORECASE)

_RECEIPT_NUMBER = re.compile(
    r"(?:чек\s*№|№\s*чека|чек\s*n)\s*[:#]?\s*([A-Za-z0-9А-Яа-я\-/]+)", re.IGNORECASE
)
_Z2_NUMBER_SAME_LINE = re.compile(
    r"номер документа[\s:№#.-]*([A-Za-z0-9А-Яа-я\-/]*\d[A-Za-z0-9А-Яа-я\-/]*)",
    re.IGNORECASE,
)
_TOKEN_WITH_DIGIT = re.compile(r"[A-Za-z0-9А-Яа-я\-/]*\d[A-Za-z0-9А-Яа-я\-/]*")

# Заголовок чека возврата: короткая строка, а не фраза из условий возврата внизу чека.
_RETURN_MARKERS = ("возврат", "қайтару")
_RETURN_MAX_WORDS = 4


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _money(value: str) -> Decimal | None:
    try:
        return Decimal(normalize_money(value))
    except (ValueError, ArithmeticError):
        return None


def _total(text: str) -> str | None:
    """Первая строка с ключевым словом итога и суммой с копейками после него."""
    for line in _lines(text):
        lowered = line.lower()
        if any(word in lowered for word in _VAT_WORDS):
            continue
        for keyword in _TOTAL_KEYWORDS:
            position = lowered.find(keyword)
            if position < 0:
                continue
            found = re.search(_MONEY, line[position + len(keyword) :])
            if found and (amount := _money(found.group())) is not None:
                return str(amount)
    return None


def _cells(line: str) -> list[str]:
    """Непустые ячейки строки таблицы; строка без разделителей это одна ячейка."""
    return [cell.strip() for cell in line.split(_CELL) if cell.strip()]


def _z2_total(text: str) -> str | None:
    """Строка «Итого» накладной: графа 8 (сумма с НДС) больше графы 9 (сумма НДС), поэтому
    берётся наибольшее денежное значение строки. Суммы ищутся в каждой ячейке отдельно."""
    for line in _lines(text):
        cells = _cells(line)
        if not cells or not cells[0].lower().startswith("итого"):
            continue
        amounts = [
            amount
            for cell in cells
            for found in re.finditer(_MONEY, cell)
            if (amount := _money(found.group())) is not None
        ]
        if amounts:
            return str(max(amounts))
    return None


def _valid_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _dates(text: str) -> list[tuple[int, date, tuple[int, int, int] | None]]:
    """Все допустимые даты текста с позицией и временем, если оно идёт следом."""
    found: list[tuple[int, date, tuple[int, int, int] | None]] = []

    for match in _DMY.finditer(text):
        day, month, year = int(match[1]), int(match[2]), int(match[3])
        if len(match[3]) == 2:
            year += 2000
        parsed = _valid_date(year, month, day)
        if parsed:
            found.append((match.start(), parsed, _time_after(text, match.end())))

    for match in _YMD.finditer(text):
        parsed = _valid_date(int(match[1]), int(match[2]), int(match[3]))
        if parsed:
            found.append((match.start(), parsed, _time_after(text, match.end())))

    return sorted(found, key=lambda item: item[0])


def _time_after(text: str, end: int) -> tuple[int, int, int] | None:
    match = _TIME.match(text, end)
    if match is None:
        return None
    hour, minute, second = int(match[1]), int(match[2]), int(match[3] or 0)
    return (hour, minute, second) if hour < 24 and minute < 60 and second < 60 else None


def moment_of(text: str) -> str | None:
    dates = _dates(text)
    if not dates:
        return None
    _, day, clock = dates[0]
    if clock is None:
        return day.isoformat()
    return datetime(day.year, day.month, day.day, *clock).isoformat()


def _date_after(text: str, heading: str) -> str | None:
    lowered = text.lower()
    position = lowered.find(heading)
    if position >= 0:
        dates = _dates(text[position:])
        if dates:
            return dates[0][1].isoformat()
    dates = _dates(text)
    return dates[0][1].isoformat() if dates else None


def _bin(text: str) -> str | None:
    for match in _BIN.finditer(text):
        if bin_is_valid(match[1]):
            return match[1]
    return None


def _receipt_number(text: str) -> str | None:
    match = _RECEIPT_NUMBER.search(text)
    return match[1] if match else None


def _z2_number(text: str) -> str | None:
    lines = _lines(text)
    for index, line in enumerate(lines):
        if "номер документа" not in line.lower():
            continue
        same = _Z2_NUMBER_SAME_LINE.search(line)
        if same:
            return same[1]
        if index + 1 < len(lines):
            token = _TOKEN_WITH_DIGIT.search(lines[index + 1])
            if token:
                return token.group()
    return None


def is_return(text: str) -> bool:
    """Заголовок чека возврата: короткая строка со словом «возврат» (или «қайтару»)."""
    for line in _lines(text):
        words = line.lower().split()
        if len(words) <= _RETURN_MAX_WORDS and any(
            marker in line.lower() for marker in _RETURN_MARKERS
        ):
            return True
    return False


def parse(doc_type: str, text: str) -> Extraction:
    """Реквизиты документа правилами. Не найденное остаётся пустым, уверенность найденного 0,5."""
    found: dict[str, str | None]
    if doc_type == "receipt":
        found = {
            "total": _total(text),
            "issued_at": moment_of(text),
            "seller_bin": _bin(text),
            "receipt_number": _receipt_number(text),
        }
    elif doc_type == "z2":
        found = {
            "total_amount_with_vat": _z2_total(text),
            "doc_date": _date_after(text, "дата составления"),
            "org_bin": _bin(text),
            "doc_number": _z2_number(text),
        }
    else:
        raise ValueError(f"резервный разбор не знает тип {doc_type}")

    header: dict[str, Raw] = {
        code: ((found[code], CONFIDENCE) if found.get(code) else (None, 0.0))
        for code in header_codes(doc_type)
    }
    return Extraction(header=header, lines=[], is_return=is_return(text))
