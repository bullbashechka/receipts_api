"""Утилиты денег, дат и БИН/ИИН (PRD §6.7, §6.9). Чистая логика, которую через API
не достать: поэтому юнит-тесты, по одному-два граничных случая."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from amounts import (
    bin_is_valid,
    format_date,
    format_datetime,
    format_money,
    normalize_money,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("12 345,00 ₸", "12345.00"),
        ("1 234,5", "1234.5"),
        ("1 234 567.80 тенге", "1234567.80"),
        ("  500 Теңге ", "500"),
        ("0,01", "0.01"),
    ],
    ids=["tenge-sign", "nbsp", "thin-spaces-and-word", "kazakh-word-and-case", "kopek"],
)
def test_normalize_money(text, expected):
    assert normalize_money(text) == Decimal(expected)


@pytest.mark.parametrize(
    "text",
    ["", "₸", "abc", "1,234.50", "NaN", "Infinity", "12 ,5 7"],
    ids=[
        "empty",
        "only-sign",
        "letters",
        "two-separators",
        "nan",
        "infinity",
        "garbage",
    ],
)
def test_normalize_money_rejects_what_is_not_a_number(text):
    with pytest.raises(ValueError):
        normalize_money(text)


def test_bin_checksum_uses_second_set_of_weights():
    # Первый набор весов даёт 10, поэтому действует второй (PRD §6.9).
    assert bin_is_valid("000740001307")
    assert not bin_is_valid("000740001308")


@pytest.mark.parametrize(
    "value",
    ["", "12345678901", "1234567890123", "00074000130a", "000 740 001 307"],
    ids=["empty", "11-digits", "13-digits", "letter", "spaces"],
)
def test_bin_must_be_twelve_digits(value):
    assert not bin_is_valid(value)


def test_bin_invalid_when_both_weight_sets_give_ten():
    # У первых 11 цифр оба набора весов дают остаток 10 (найдено перебором): такой номер
    # недействителен при любом двенадцатом разряде.
    assert not any(bin_is_valid(f"00000000281{digit}") for digit in range(10))


def test_format_money():
    assert format_money(Decimal(12345)) == "12 345,00 ₸"
    assert format_money(Decimal("0.5")) == "0,50 ₸"
    assert format_money(Decimal("1234567.891")) == "1 234 567,89 ₸"


def test_format_date_uses_app_timezone():
    # 20:00 UTC уже следующий день в Алматы (UTC+5).
    moment = datetime(2026, 3, 31, 20, 0, tzinfo=UTC)

    assert format_date(moment) == "01.04.2026"
    assert format_datetime(moment) == "01.04.2026 01:00"
    assert format_date(date(2026, 3, 31)) == "31.03.2026"
