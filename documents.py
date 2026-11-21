"""Документы: схемы полей чека и накладной З-2 (PRD §5) и правила проверки значений.

Здесь нет SQL и HTTP. Ограничения совпадают с типами колонок в базе (NUMERIC(15,2),
NUMERIC(15,3), INTEGER, текст без NUL), поэтому значение, прошедшее схему, не может
дать DataError при записи.

Все поля необязательны: черновик с любым набором полей сохраняется. Обязательность
полей нужна только для подтверждения (этап 2) и описана в REQUIRED_*.
"""

import re
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Protocol

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
)

from config import APP_TZ

YEAR_MIN = 1900
YEAR_MAX = 2100

_CENTS = Decimal("0.01")
_THOUSANDTHS = Decimal("0.001")
_BIN_PATTERN = re.compile(r"[0-9]{12}")


def _check_year(value: Any) -> Any:
    if not YEAR_MIN <= value.year <= YEAR_MAX:
        raise ValueError(f"год должен быть от {YEAR_MIN} до {YEAR_MAX}")
    return value


def _to_app_timezone(value: datetime) -> datetime:
    # Год проверяется до перевода пояса: у года 1 перевод назад уходит за границу datetime.
    _check_year(value)
    if value.tzinfo is None:
        return value.replace(tzinfo=APP_TZ)
    return value.astimezone(APP_TZ)


def _blank_to_none(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _check_text(value: str) -> str:
    # Postgres не хранит NUL ни в text, ни в JSONB, а одиночный суррогат не кодируется в UTF-8.
    if "\x00" in value:
        raise ValueError("текст содержит недопустимый символ")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("текст содержит недопустимый символ") from None
    return value


def _clean_bin(value: Any) -> Any:
    if isinstance(value, str):
        return re.sub(r"\s+", "", value) or None
    return value


def _check_bin(value: str | None) -> str | None:
    # Контрольный разряд здесь не проверяется: это замечание (проверка BIN_CHECKSUM), а не
    # причина отказать в сохранении. Иначе распознанный документ с опечаткой не сохранить.
    if value is not None and not _BIN_PATTERN.fullmatch(value):
        raise ValueError("БИН/ИИН должен состоять из 12 цифр")
    return value


Money = Annotated[
    Decimal,
    Field(ge=0, max_digits=15, decimal_places=2),
    AfterValidator(lambda value: value.quantize(_CENTS)),
]

Quantity = Annotated[
    Decimal,
    Field(gt=0, max_digits=15, decimal_places=3),
    AfterValidator(lambda value: value.quantize(_THOUSANDTHS)),
]

Text = Annotated[
    Annotated[
        str,
        StringConstraints(strip_whitespace=True, max_length=500),
        AfterValidator(_check_text),
    ]
    | None,
    BeforeValidator(_blank_to_none),
]

LongText = Annotated[
    Annotated[
        str,
        StringConstraints(strip_whitespace=True, max_length=1000),
        AfterValidator(_check_text),
    ]
    | None,
    BeforeValidator(_blank_to_none),
]

Code = Annotated[
    Annotated[
        str,
        StringConstraints(strip_whitespace=True, max_length=20),
        AfterValidator(_check_text),
    ]
    | None,
    BeforeValidator(_blank_to_none),
]

Bin = Annotated[
    str | None,
    BeforeValidator(_clean_bin),
    AfterValidator(_check_bin),
]

Date = Annotated[date, AfterValidator(_check_year)]

Moment = Annotated[datetime, AfterValidator(_to_app_timezone)]

CategoryId = Annotated[int, Field(gt=0, le=2**31 - 1)]

LineNumber = Annotated[int, Field(ge=1, le=100_000)]


class _Schema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReceiptFields(_Schema):
    """Шапка кассового чека ККМ (§5.1) и скидка на весь чек."""

    seller_name: Text = None
    seller_bin: Bin = None
    rnm: Text = None
    znm: Text = None
    fiscal_sign: Text = None
    receipt_number: Text = None
    issued_at: Moment | None = None
    total: Money | None = None
    vat_total: Money | None = None
    payment_method: Literal["cash", "card", "mixed", "other"] | None = None
    discount: Money | None = None


class ReceiptLine(_Schema):
    """Строка кассового чека (§5.1) и скидка на позицию."""

    name: Text = None
    quantity: Quantity | None = None
    price: Money | None = None
    amount: Money | None = None
    discount: Money | None = None
    vat_rate: Code = None
    vat_amount: Money | None = None
    category_id: CategoryId | None = None


class Z2Fields(_Schema):
    """Накладная З-2 без строк (§5.2): шапка, участники, итоги, прописью, подписи, доверенность."""

    org_name: Text = None
    org_bin: Bin = None
    doc_number: Text = None
    doc_date: Date | None = None
    sender_name: Text = None
    recipient_name: Text = None
    responsible_person: Text = None
    transport_org: Text = None
    ttn_number: Text = None
    ttn_date: Date | None = None
    total_qty_to_release: Quantity | None = None
    total_qty_released: Quantity | None = None
    total_amount_with_vat: Money | None = None
    total_vat: Money | None = None
    qty_in_words: LongText = None
    amount_in_words: LongText = None
    release_permitted_position: Text = None
    release_permitted_name: Text = None
    chief_accountant_name: Text = None
    released_by_name: Text = None
    received_by_name: Text = None
    poa_number: Text = None
    poa_date: Date | None = None
    poa_issued_to: Text = None
    prices_include_vat: bool | None = None


class Z2Line(_Schema):
    """Строка накладной З-2: графы 1-9 и ставка НДС (§5.2). Категории у строк З-2 нет."""

    line_no: LineNumber | None = None
    name: Text = None
    nomenclature_number: Text = None
    unit: Text = None
    qty_to_release: Quantity | None = None
    qty_released: Quantity | None = None
    price: Money | None = None
    amount_with_vat: Money | None = None
    vat_amount: Money | None = None
    vat_rate: Code = None


HEADER_MODELS: dict[str, type[BaseModel]] = {"receipt": ReceiptFields, "z2": Z2Fields}
LINE_MODELS: dict[str, type[BaseModel]] = {"receipt": ReceiptLine, "z2": Z2Line}

# Поля, без которых документ нельзя подтвердить (колонка «Обяз.» в PRD §5). Использует
# подтверждение и проверка REQUIRED_FIELDS на этапе 2.
REQUIRED_HEADER: dict[str, set[str]] = {
    "receipt": {"issued_at", "total"},
    "z2": {"org_name", "doc_number", "doc_date", "total_amount_with_vat"},
}
REQUIRED_LINE: dict[str, set[str]] = {
    "receipt": {"name", "amount"},
    "z2": {"line_no", "name", "qty_released", "price", "amount_with_vat"},
}


class _HasPeriod(Protocol):
    @property
    def valid_from(self) -> date | None: ...

    @property
    def valid_to(self) -> date | None: ...


def active_vat_rates[T: _HasPeriod](rates: Iterable[T], on_date: date) -> list[T]:
    """Ставки, действующие на дату. Обе границы периода включительно, пустая граница
    означает «без ограничения»."""
    return [
        rate
        for rate in rates
        if (rate.valid_from is None or rate.valid_from <= on_date)
        and (rate.valid_to is None or on_date <= rate.valid_to)
    ]
