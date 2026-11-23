"""Деньги, даты и БИН/ИИН: нормализация текста из документа, проверка контрольного разряда
и форматирование для бота и Excel (PRD §6.7, §6.9, §6.16). Только чистые функции."""

import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from config import APP_TZ

NBSP = " "
TENGE_SIGN = "₸"

_CENTS = Decimal("0.01")
_CURRENCY_WORDS = ("тенге", "теңге", TENGE_SIGN)

# Целое или число с разрядами по три цифры через пробел, затем необязательная дробная часть
# через запятую или точку. Пробел внутри числа допустим только между разрядами: «12 ,5 7»
# или «1,234.50» числом не считаются.
_MONEY_PATTERN = re.compile(r"-?(?:\d+|\d{1,3}(?:\s\d{3})+)(?:[.,]\d+)?")

_BIN_PATTERN = re.compile(r"[0-9]{12}")
_BIN_WEIGHTS = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)
_BIN_WEIGHTS_SECOND = (3, 4, 5, 6, 7, 8, 9, 10, 11, 1, 2)


def normalize_money(text: str) -> Decimal:
    """Число из денежной записи документа: «12 345,00 ₸» → 12345.00.

    Убирает пробелы между разрядами (в том числе неразрывные и узкие), заменяет запятую
    точкой, отбрасывает «₸», «тенге» и «теңге». ValueError, если остаток не число."""
    cleaned = text.casefold()
    for word in _CURRENCY_WORDS:
        cleaned = cleaned.replace(word, "")
    cleaned = cleaned.strip()

    if not _MONEY_PATTERN.fullmatch(cleaned):
        raise ValueError(f"не денежная сумма: {text!r}")

    return Decimal("".join(cleaned.split()).replace(",", "."))


def _bin_remainder(digits: list[int], weights: tuple[int, ...]) -> int:
    return (
        sum(digit * weight for digit, weight in zip(digits, weights, strict=False)) % 11
    )


def bin_is_valid(value: str) -> bool:
    """Проверка контрольного разряда БИН/ИИН (PRD §6.9).

    Сначала остаток считается с весами 1..11, и если он равен 10, то со вторым набором.
    Если и он равен 10, номер недействителен. Иначе номер действителен, когда остаток
    совпадает с двенадцатой цифрой. Пробелы не убираются: это делает схема поля."""
    if not _BIN_PATTERN.fullmatch(value):
        return False

    digits = [int(char) for char in value]

    remainder = _bin_remainder(digits[:11], _BIN_WEIGHTS)
    if remainder == 10:
        remainder = _bin_remainder(digits[:11], _BIN_WEIGHTS_SECOND)
        if remainder == 10:
            return False

    return remainder == digits[11]


def format_money(value: Decimal) -> str:
    """Сумма для людей: «12 345,00 ₸». Пробелы неразрывные, чтобы сумма не переносилась."""
    rounded = value.quantize(_CENTS, rounding=ROUND_HALF_UP)
    text = f"{rounded:,.2f}".replace(",", NBSP).replace(".", ",")
    return f"{text}{NBSP}{TENGE_SIGN}"


def _local(value: datetime) -> datetime:
    # Момент без пояса считается местным, как и при вводе (тип Moment в documents.py).
    if value.tzinfo is None:
        return value.replace(tzinfo=APP_TZ)
    return value.astimezone(APP_TZ)


def format_date(value: date | datetime) -> str:
    """Дата ДД.ММ.ГГГГ. Момент времени сначала переводится в APP_TIMEZONE."""
    if isinstance(value, datetime):
        value = _local(value)
    return f"{value:%d.%m.%Y}"


def format_datetime(value: datetime) -> str:
    """Дата и время ДД.ММ.ГГГГ ЧЧ:ММ в APP_TIMEZONE."""
    return f"{_local(value):%d.%m.%Y %H:%M}"
