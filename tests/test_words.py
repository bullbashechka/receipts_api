"""Числа прописью (PRD §6.9, проверка WORDS_MATCH): русский и казахский. Чистая логика,
которую через API не достать, поэтому юнит-тесты."""

from decimal import Decimal

import pytest

from words import WordsParseError, parse_words


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Сто двадцать тысяч тенге 00 тиын", "120000.00"),
        ("Две тысячи триста сорок пять тенге пятьдесят тиын", "2345.50"),
        ("Двадцать одна тысяча тенге 05 тиын", "21000.05"),
        ("Один миллион двести тысяч тенге", "1200000.00"),
        ("Одиннадцать тенге 99 тиын", "11.99"),
        ("тысяча тенге", "1000.00"),
        ("Ноль тенге 00 тиын", "0.00"),
        ("  ДЕВЯТЬСОТ  девяносто-девять, тенге;  ", "999.00"),
    ],
    ids=[
        "prd-example",
        "words-tiyn",
        "digits-tiyn-with-zero",
        "million-without-tiyn",
        "teen",
        "bare-scale",
        "zero",
        "case-spaces-punctuation",
    ],
)
def test_russian_amount(text, expected):
    assert parse_words(text) == Decimal(expected)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("жүз жиырма мың теңге 00 тиын", "120000.00"),
        ("Екі мың үш жүз қырық бес теңге елу тиын", "2345.50"),
        ("бір миллион екі жүз мың теңге", "1200000.00"),
        ("он бір теңге", "11.00"),
        ("жуз жиырма мын тенге", "120000.00"),
    ],
    ids=[
        "hundred-twenty-thousand",
        "mixed-words-tiyn",
        "million",
        "ten-one",
        "no-diacritics",
    ],
)
def test_kazakh_amount(text, expected):
    assert parse_words(text) == Decimal(expected)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("двадцать пять", 25), ("Десять", 10), ("бес жүз он", 510), ("Сто", 100)],
    ids=["twenty-five", "ten", "kazakh", "hundred"],
)
def test_quantity_without_currency_is_a_whole_number(text, expected):
    assert parse_words(text) == Decimal(expected)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("одна целая пять десятых", "1.5"),
        ("три целых сто двадцать пять тысячных", "3.125"),
        ("тоқсан екі бүтін оннан бес", "92.5"),
        ("екі бүтін жүзден жиырма бес", "2.25"),
    ],
    ids=["one-and-a-half", "thousandths", "kazakh-tenths", "kazakh-hundredths"],
)
def test_fractional_quantity(text, expected):
    assert parse_words(text) == Decimal(expected)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "тенге",
        "абракадабра тенге",
        "сто сто тенге",
        "двадцать двадцать",
        "двенадцать пять",
        "тысяча миллион",
        "сто тенге 100 тиын",
        "сто тенге 00",
        "00 тиын",
        "сто тиын",
        "сто тенге пятьдесят тиын двадцать",
        "две целых двенадцать десятых",
        "две целых пять",
        "пять десятых",
        "две целых пять десятых тенге",
    ],
    ids=[
        "empty",
        "currency-only",
        "unknown-word",
        "repeated-hundreds",
        "repeated-tens",
        "teen-then-unit",
        "scales-in-wrong-order",
        "tiyn-over-99",
        "tiyn-without-word",
        "tiyn-without-tenge",
        "tiyn-as-main-part",
        "trailing-words",
        "numerator-not-below-denominator",
        "fraction-without-denominator",
        "fraction-without-whole-part",
        "fraction-of-money",
    ],
)
def test_text_that_does_not_parse_is_an_error(text):
    with pytest.raises(WordsParseError):
        parse_words(text)
