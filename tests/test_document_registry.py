"""Колонки реестра, которые вычисляются из полей документа (задача 1.2/1.7).

Они дублируют часть полей ради фильтров и сортировки, поэтому здесь проверяется, что
из каких полей берётся, в том числе дата чека в часовом поясе APP_TIMEZONE."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from documents import registry_columns

pytestmark = pytest.mark.no_auth

ALMATY = timezone(timedelta(hours=5))

EMPTY = {
    "doc_number": None,
    "doc_date": None,
    "issued_at": None,
    "counterparty_name": None,
    "counterparty_bin": None,
    "fiscal_sign": None,
    "total": None,
    "vat_total": None,
}


def stored(**values):
    """Поля в том виде, как они лежат в documents.fields."""
    return {
        code: {"value": value, "confidence": 1.0, "source": "user"}
        for code, value in values.items()
    }


def test_receipt_columns():
    columns = registry_columns(
        "receipt",
        stored(
            seller_name="ТОО Магнум",
            seller_bin="000740001307",
            receipt_number="42",
            fiscal_sign="777",
            issued_at="2026-03-01T14:30:00+05:00",
            total="650.00",
            vat_total="69.64",
        ),
    )

    assert columns == {
        "doc_number": "42",
        "doc_date": date(2026, 3, 1),
        "issued_at": datetime(2026, 3, 1, 14, 30, tzinfo=ALMATY),
        "counterparty_name": "ТОО Магнум",
        "counterparty_bin": "000740001307",
        "fiscal_sign": "777",
        "total": Decimal("650.00"),
        "vat_total": Decimal("69.64"),
    }


def test_receipt_date_is_the_local_date_not_the_utc_date():
    """Чек в 01:00 по Алматы это ещё вчера по UTC. Реестр группирует по местной дате."""
    columns = registry_columns("receipt", stored(issued_at="2026-03-01T20:00:00+00:00"))

    assert columns["doc_date"] == date(2026, 3, 2)


def test_empty_receipt_has_empty_columns():
    assert registry_columns("receipt", {}) == EMPTY


def test_z2_columns():
    columns = registry_columns(
        "z2",
        stored(
            org_name="ТОО Поставщик",
            org_bin="000740001307",
            doc_number="15",
            doc_date="2026-03-01",
            total_amount_with_vat="120000.00",
            total_vat="12857.14",
        ),
    )

    assert columns == {
        "doc_number": "15",
        "doc_date": date(2026, 3, 1),
        "issued_at": None,
        "counterparty_name": "ТОО Поставщик",
        "counterparty_bin": "000740001307",
        "fiscal_sign": None,
        "total": Decimal("120000.00"),
        "vat_total": Decimal("12857.14"),
    }


def test_empty_z2_has_empty_columns():
    assert registry_columns("z2", {}) == EMPTY


@pytest.mark.parametrize(
    "fields, expected",
    [
        pytest.param(
            {"org_name": "Организация", "sender_name": "Отправитель"},
            "Организация",
            id="organization_wins",
        ),
        pytest.param(
            {"sender_name": "Отправитель"}, "Отправитель", id="sender_when_no_org"
        ),
        pytest.param(
            {"recipient_name": "Получатель"}, None, id="recipient_is_not_used"
        ),
    ],
)
def test_z2_counterparty_falls_back_to_sender(fields, expected):
    columns = registry_columns("z2", stored(**fields))

    assert columns["counterparty_name"] == expected
