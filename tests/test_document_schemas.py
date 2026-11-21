"""Схемы полей документов (задача 1.1): что принимается, что даёт ошибку и как значения
приводятся к виду, который кладётся в базу."""

from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from documents import (
    HEADER_MODELS,
    LINE_MODELS,
    REQUIRED_HEADER,
    REQUIRED_LINE,
    ReceiptFields,
    ReceiptLine,
    Z2Fields,
    Z2Line,
)

# Схемы проверяются напрямую, пользователь и HTTP не нужны.
pytestmark = pytest.mark.no_auth

ALMATY = timezone(timedelta(hours=5))


def error_locs(model: type[BaseModel], data: dict[str, Any]) -> list[tuple]:
    with pytest.raises(ValidationError) as error:
        model.model_validate(data)
    return [item["loc"] for item in error.value.errors()]


@pytest.mark.parametrize(
    "value, expected",
    [
        pytest.param("100", "100.00", id="whole_number"),
        pytest.param("100.1", "100.10", id="one_decimal_padded"),
        pytest.param(100.5, "100.50", id="float"),
        pytest.param("0", "0.00", id="zero"),
        pytest.param("9999999999999.99", "9999999999999.99", id="upper_limit"),
        pytest.param("1e2", "100.00", id="exponent_notation"),
    ],
)
def test_money_is_normalized_to_two_decimals(value, expected):
    fields = ReceiptFields.model_validate({"total": value})

    assert fields.model_dump(mode="json")["total"] == expected


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("100.001", id="three_decimals"),
        pytest.param("-0.01", id="negative"),
        pytest.param("10000000000000", id="over_upper_limit"),
        pytest.param("abc", id="not_a_number"),
        pytest.param("NaN", id="nan"),
        pytest.param("Infinity", id="infinity"),
    ],
)
def test_money_rejects_invalid(value):
    assert error_locs(ReceiptFields, {"total": value}) == [("total",)]


def test_every_money_field_has_the_same_limits():
    money_fields = [
        (ReceiptFields, "vat_total"),
        (ReceiptFields, "discount"),
        (ReceiptLine, "price"),
        (ReceiptLine, "amount"),
        (ReceiptLine, "discount"),
        (ReceiptLine, "vat_amount"),
        (Z2Fields, "total_amount_with_vat"),
        (Z2Fields, "total_vat"),
        (Z2Line, "price"),
        (Z2Line, "amount_with_vat"),
        (Z2Line, "vat_amount"),
    ]

    for model, name in money_fields:
        assert error_locs(model, {name: "0.001"}) == [(name,)], (model, name)
        assert error_locs(model, {name: "-1"}) == [(name,)], (model, name)
        assert error_locs(model, {name: "10000000000000"}) == [(name,)], (model, name)


@pytest.mark.parametrize(
    "value, expected",
    [
        pytest.param("2", "2.000", id="whole_number"),
        pytest.param("0.001", "0.001", id="smallest"),
        pytest.param("1.5", "1.500", id="one_decimal"),
    ],
)
def test_quantity_is_normalized_to_three_decimals(value, expected):
    line = ReceiptLine.model_validate({"quantity": value})

    assert line.model_dump(mode="json")["quantity"] == expected


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("0", id="zero"),
        pytest.param("-1", id="negative"),
        pytest.param("1.0001", id="four_decimals"),
        pytest.param("10000000000000", id="too_many_digits"),
    ],
)
def test_quantity_rejects_invalid(value):
    assert error_locs(ReceiptLine, {"quantity": value}) == [("quantity",)]


@pytest.mark.parametrize(
    "model, name",
    [
        pytest.param(Z2Line, "qty_to_release", id="z2_line_qty_to_release"),
        pytest.param(Z2Line, "qty_released", id="z2_line_qty_released"),
        pytest.param(Z2Fields, "total_qty_to_release", id="z2_total_qty_to_release"),
        pytest.param(Z2Fields, "total_qty_released", id="z2_total_qty_released"),
    ],
)
def test_z2_quantities_follow_the_same_rules(model, name):
    assert error_locs(model, {name: "0"}) == [(name,)]
    assert error_locs(model, {name: "1.0001"}) == [(name,)]
    assert model.model_validate({name: "3"}).model_dump(mode="json")[name] == "3.000"


@pytest.mark.parametrize(
    "value, expected",
    [
        pytest.param("000740001307", "000740001307", id="plain"),
        pytest.param("000 740 001 307", "000740001307", id="spaces_removed"),
        pytest.param("0007 40001307", "000740001307", id="non_breaking_space"),
        pytest.param("  ", None, id="blank_is_empty"),
        pytest.param(None, None, id="null"),
    ],
)
@pytest.mark.parametrize(
    "model, name",
    [
        pytest.param(ReceiptFields, "seller_bin", id="receipt"),
        pytest.param(Z2Fields, "org_bin", id="z2"),
    ],
)
def test_bin_is_cleaned(model, name, value, expected):
    fields = model.model_validate({name: value})

    assert getattr(fields, name) == expected


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("00074000130", id="eleven_digits"),
        pytest.param("0007400013071", id="thirteen_digits"),
        pytest.param("00074000130a", id="letter"),
        pytest.param("٠٠٠٧٤٠٠٠١٣٠٧", id="non_ascii_digits"),
        pytest.param(740001307, id="number_instead_of_string"),
    ],
)
def test_bin_rejects_invalid(value):
    assert error_locs(ReceiptFields, {"seller_bin": value}) == [("seller_bin",)]


def test_bin_error_is_in_russian():
    with pytest.raises(ValidationError) as error:
        ReceiptFields.model_validate({"seller_bin": "123"})

    assert "12 цифр" in error.value.errors()[0]["msg"]


def test_bin_with_wrong_checksum_is_still_accepted():
    """Контрольный разряд проверяет проверка BIN_CHECKSUM (этап 2): распознанный документ
    с опечаткой в БИН нельзя оставлять несохранимым."""
    fields = ReceiptFields.model_validate({"seller_bin": "000740001308"})

    assert fields.seller_bin == "000740001308"


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("2026-02-31", id="february_31"),
        pytest.param("2026-13-01", id="month_13"),
        pytest.param("0001-01-01", id="year_one"),
        pytest.param("1899-12-31", id="before_1900"),
        pytest.param("2101-01-01", id="after_2100"),
        pytest.param("не дата", id="not_a_date"),
    ],
)
def test_z2_date_rejects_invalid(value):
    assert error_locs(Z2Fields, {"doc_date": value}) == [("doc_date",)]


@pytest.mark.parametrize("name", ["doc_date", "ttn_date", "poa_date"])
def test_z2_dates_are_plain_dates(name):
    fields = Z2Fields.model_validate({name: "2026-03-31"})

    assert getattr(fields, name) == date(2026, 3, 31)
    assert fields.model_dump(mode="json")[name] == "2026-03-31"


def test_receipt_time_without_zone_is_in_app_timezone():
    fields = ReceiptFields.model_validate({"issued_at": "2026-03-01T14:30:00"})

    assert fields.issued_at == datetime(2026, 3, 1, 14, 30, tzinfo=ALMATY)
    assert fields.model_dump(mode="json")["issued_at"] == "2026-03-01T14:30:00+05:00"


def test_receipt_time_with_zone_is_converted_to_app_timezone():
    fields = ReceiptFields.model_validate({"issued_at": "2026-03-01T09:30:00Z"})

    assert fields.issued_at == datetime(2026, 3, 1, 9, 30, tzinfo=UTC)
    assert fields.model_dump(mode="json")["issued_at"] == "2026-03-01T14:30:00+05:00"


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("0001-01-01T00:00:00+14:00", id="year_one_with_zone"),
        pytest.param("2101-01-01T00:00:00", id="after_2100"),
        pytest.param("2026-02-31T10:00:00", id="february_31"),
    ],
)
def test_receipt_time_rejects_invalid(value):
    assert error_locs(ReceiptFields, {"issued_at": value}) == [("issued_at",)]


@pytest.mark.parametrize(
    "value, expected",
    [
        pytest.param("  Магнум  ", "Магнум", id="trimmed"),
        pytest.param("", None, id="empty_is_null"),
        pytest.param("   ", None, id="blank_is_null"),
        pytest.param("x" * 500, "x" * 500, id="max_length"),
    ],
)
def test_text_is_trimmed(value, expected):
    assert ReceiptFields.model_validate({"seller_name": value}).seller_name == expected


def test_text_rejects_too_long():
    assert error_locs(ReceiptFields, {"seller_name": "x" * 501}) == [("seller_name",)]


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("a\x00b", id="nul_character"),
        pytest.param("a\ud800b", id="lone_surrogate"),
    ],
)
def test_text_rejects_characters_the_database_cannot_store(value):
    """Postgres не принимает NUL в text и JSONB, а одиночный суррогат не кодируется в UTF-8.
    Без этой проверки такая строка дала бы 500 при записи."""
    assert error_locs(ReceiptFields, {"seller_name": value}) == [("seller_name",)]
    assert error_locs(Z2Fields, {"amount_in_words": value}) == [("amount_in_words",)]
    assert error_locs(ReceiptLine, {"vat_rate": value}) == [("vat_rate",)]


def test_amount_in_words_allows_longer_text():
    fields = Z2Fields.model_validate({"amount_in_words": "x" * 1000})

    assert fields.amount_in_words == "x" * 1000
    assert error_locs(Z2Fields, {"amount_in_words": "x" * 1001}) == [
        ("amount_in_words",)
    ]


@pytest.mark.parametrize("value", ["cash", "card", "mixed", "other", None])
def test_payment_method_accepts_known_values(value):
    assert ReceiptFields.model_validate({"payment_method": value}).payment_method == (
        value
    )


def test_payment_method_rejects_unknown_value():
    assert error_locs(ReceiptFields, {"payment_method": "crypto"}) == [
        ("payment_method",)
    ]


@pytest.mark.parametrize(
    "model, data",
    [
        pytest.param(ReceiptFields, {"org_name": "x"}, id="z2_field_in_receipt"),
        pytest.param(Z2Fields, {"seller_name": "x"}, id="receipt_field_in_z2"),
        pytest.param(ReceiptFields, {"unknown": 1}, id="unknown_field_in_receipt"),
        pytest.param(
            ReceiptLine, {"amount_with_vat": "1"}, id="z2_field_in_receipt_line"
        ),
        pytest.param(Z2Line, {"category_id": 1}, id="category_in_z2_line"),
        pytest.param(Z2Line, {"amount": "1"}, id="receipt_field_in_z2_line"),
    ],
)
def test_fields_of_another_document_type_are_rejected(model, data):
    (loc,) = error_locs(model, data)

    assert loc == (next(iter(data)),)


@pytest.mark.parametrize("model", [ReceiptFields, Z2Fields, ReceiptLine, Z2Line])
def test_empty_draft_is_valid(model):
    instance = model.model_validate({})

    assert instance.model_fields_set == set()


def test_unset_fields_are_told_apart_from_null():
    """PATCH опирается на это: переданный null очищает поле, а не переданное не трогается."""
    fields = ReceiptFields.model_validate({"seller_name": None, "total": "5"})

    assert fields.model_fields_set == {"seller_name", "total"}


@pytest.mark.parametrize("value", [0, -1, "x"])
def test_z2_line_number_must_be_positive_integer(value):
    assert error_locs(Z2Line, {"line_no": value}) == [("line_no",)]


@pytest.mark.parametrize("value", [0, -1, 2**31])
def test_category_id_must_fit_the_database_column(value):
    assert error_locs(ReceiptLine, {"category_id": value}) == [("category_id",)]


def test_category_id_accepts_the_largest_column_value():
    assert (
        ReceiptLine.model_validate({"category_id": 2**31 - 1}).category_id == 2**31 - 1
    )


def test_z2_line_number_must_fit_the_database_column():
    assert error_locs(Z2Line, {"line_no": 100_001}) == [("line_no",)]
    assert Z2Line.model_validate({"line_no": 100_000}).line_no == 100_000


def test_z2_prices_include_vat_is_a_flag():
    assert Z2Fields.model_validate({"prices_include_vat": True}).prices_include_vat
    assert error_locs(Z2Fields, {"prices_include_vat": "maybe"}) == [
        ("prices_include_vat",)
    ]


@pytest.mark.parametrize("doc_type", ["receipt", "z2"])
def test_required_codes_exist_in_the_schema(doc_type):
    assert REQUIRED_HEADER[doc_type] <= set(HEADER_MODELS[doc_type].model_fields)
    assert REQUIRED_LINE[doc_type] <= set(LINE_MODELS[doc_type].model_fields)


def test_required_codes_follow_the_prd():
    assert REQUIRED_HEADER["receipt"] == {"issued_at", "total"}
    assert REQUIRED_LINE["receipt"] == {"name", "amount"}
    assert REQUIRED_HEADER["z2"] == {
        "org_name",
        "doc_number",
        "doc_date",
        "total_amount_with_vat",
    }
    assert REQUIRED_LINE["z2"] == {
        "line_no",
        "name",
        "qty_released",
        "price",
        "amount_with_vat",
    }
