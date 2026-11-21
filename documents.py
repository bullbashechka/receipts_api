"""Документы: схемы полей чека и накладной З-2 (PRD §5) и правила проверки значений.

Здесь нет SQL и HTTP. Ограничения совпадают с типами колонок в базе (NUMERIC(15,2),
NUMERIC(15,3), INTEGER, текст без NUL), поэтому значение, прошедшее схему, не может
дать DataError при записи.

Все поля необязательны: черновик с любым набором полей сохраняется. Обязательность
полей нужна только для подтверждения (этап 2) и описана в REQUIRED_*.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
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


class Status(StrEnum):
    """Статус документа (PRD §6.10). Коды идут в API, названия в интерфейс."""

    UPLOADED = "uploaded"
    PROCESSING = "processing"
    NEEDS_REVIEW = "needs_review"
    VERIFIED = "verified"
    FAILED = "failed"


STATUS_NAMES: dict[Status, str] = {
    Status.UPLOADED: "загружен",
    Status.PROCESSING: "распознаётся",
    Status.NEEDS_REVIEW: "требует проверки",
    Status.VERIFIED: "проверен",
    Status.FAILED: "ошибка обработки",
}

# Источники значений поля (PRD §5). Введённое человеком значение всегда уверенное.
SOURCE_USER = "user"
SOURCE_COMPUTED = "computed"
USER_CONFIDENCE = 1.0

# Колонки document_lines, общие для чека и З-2.
LINE_COLUMNS = (
    "line_no",
    "name",
    "nomenclature_number",
    "unit",
    "qty_to_release",
    "quantity",
    "price",
    "amount",
    "discount",
    "vat_rate",
    "vat_amount",
    "category_id",
)

# Код поля строки в API -> колонка. Отличаются только графы З-2: «отпущено» (графа 6)
# лежит в quantity, «сумма с НДС» (графа 8) в amount.
CODE_TO_COLUMN: dict[str, dict[str, str]] = {
    "receipt": {code: code for code in ReceiptLine.model_fields},
    "z2": {
        **{code: code for code in Z2Line.model_fields},
        "qty_released": "quantity",
        "amount_with_vat": "amount",
    },
}


@dataclass(frozen=True)
class LineRecord:
    """Строка документа в виде, готовом к записи в document_lines.

    columns: колонка -> значение (все колонки из LINE_COLUMNS, пустые None).
    confidence и sources: код поля -> уверенность и источник, только для заполненных."""

    columns: dict[str, Any]
    confidence: dict[str, float]
    sources: dict[str, str]


def _empty_field() -> dict[str, Any]:
    return {"value": None, "confidence": None, "source": None}


def new_fields(fields: BaseModel) -> dict[str, dict[str, Any]]:
    """Поля шапки, введённые пользователем, в виде для documents.fields: значение,
    уверенность 1,0 и источник user. Пустые поля не сохраняются."""
    values = fields.model_dump(mode="json", exclude_none=True)
    return {
        code: {
            "value": value,
            "confidence": USER_CONFIDENCE,
            "source": SOURCE_USER,
        }
        for code, value in values.items()
    }


def new_line_record(doc_type: str, line: BaseModel, position: int) -> LineRecord:
    """Строка, введённая пользователем. Недостающее заполняется сама, с источником computed:
    количество в строке чека равно 1, номер по порядку в З-2 равен позиции."""
    values = line.model_dump(exclude_none=True)
    sources = {code: SOURCE_USER for code in values}

    if doc_type == "receipt" and "quantity" not in values:
        values["quantity"] = Decimal(1).quantize(_THOUSANDTHS)
        sources["quantity"] = SOURCE_COMPUTED
    if doc_type == "z2" and "line_no" not in values:
        values["line_no"] = position
        sources["line_no"] = SOURCE_COMPUTED

    columns: dict[str, Any] = dict.fromkeys(LINE_COLUMNS)
    for code, value in values.items():
        columns[CODE_TO_COLUMN[doc_type][code]] = value

    return LineRecord(
        columns=columns,
        confidence=dict.fromkeys(values, USER_CONFIDENCE),
        sources=sources,
    )


def expand_header(
    doc_type: str, stored_fields: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """Все поля шапки типа документа: сохранённые как есть, остальные пустые."""
    return {
        code: stored_fields.get(code) or _empty_field()
        for code in HEADER_MODELS[doc_type].model_fields
    }


def expand_line(
    doc_type: str,
    columns: Mapping[str, Any],
    confidence: Mapping[str, float],
    sources: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    """Все поля строки типа документа по колонкам из базы, с кодами полей из PRD."""
    mapping = CODE_TO_COLUMN[doc_type]
    model = LINE_MODELS[doc_type].model_validate(
        {code: columns.get(column) for code, column in mapping.items()}
    )

    expanded = {}
    for code, value in model.model_dump(mode="json").items():
        if value is None:
            expanded[code] = _empty_field()
        else:
            expanded[code] = {
                "value": value,
                "confidence": confidence.get(code),
                "source": sources.get(code),
            }
    return expanded


def _receipt_columns(fields: ReceiptFields) -> dict[str, Any]:
    return {
        "doc_number": fields.receipt_number,
        # Реестр показывает местную дату: чек в 01:00 по Алматы это ещё вчера по UTC.
        "doc_date": fields.issued_at.astimezone(APP_TZ).date()
        if fields.issued_at
        else None,
        "issued_at": fields.issued_at,
        "counterparty_name": fields.seller_name,
        "counterparty_bin": fields.seller_bin,
        "fiscal_sign": fields.fiscal_sign,
        "total": fields.total,
        "vat_total": fields.vat_total,
    }


def _z2_columns(fields: Z2Fields) -> dict[str, Any]:
    return {
        "doc_number": fields.doc_number,
        "doc_date": fields.doc_date,
        "issued_at": None,
        # Контрагент З-2 это организация из шапки формы. Если её не заполнили, берём отправителя.
        "counterparty_name": fields.org_name or fields.sender_name,
        "counterparty_bin": fields.org_bin,
        "fiscal_sign": None,
        "total": fields.total_amount_with_vat,
        "vat_total": fields.total_vat,
    }


def registry_columns(doc_type: str, stored_fields: Mapping[str, Any]) -> dict[str, Any]:
    """Колонки documents, дублирующие поля ради фильтров и сортировки реестра. Считаются
    из documents.fields при каждой записи и отдельно не меняются."""
    values = {code: item["value"] for code, item in stored_fields.items()}

    match doc_type:
        case "receipt":
            return _receipt_columns(ReceiptFields.model_validate(values))
        case "z2":
            return _z2_columns(Z2Fields.model_validate(values))

    raise ValueError(f"неизвестный тип документа: {doc_type}")
