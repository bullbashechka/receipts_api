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
    ValidationError,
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


# Названия полей для сообщений проверок и для Excel (PRD §5, §6.16). Код поля в API один
# для типа документа, название то, что видит человек.
HEADER_LABELS: dict[str, dict[str, str]] = {
    "receipt": {
        "seller_name": "Продавец",
        "seller_bin": "БИН/ИИН продавца",
        "rnm": "РНМ",
        "znm": "ЗНМ",
        "fiscal_sign": "Фискальный признак",
        "receipt_number": "Номер чека",
        "issued_at": "Дата и время",
        "total": "Итог",
        "vat_total": "В том числе НДС",
        "payment_method": "Способ оплаты",
        "discount": "Скидка на чек",
    },
    "z2": {
        "org_name": "Организация",
        "org_bin": "ИИН/БИН",
        "doc_number": "Номер документа",
        "doc_date": "Дата составления",
        "sender_name": "Организация-отправитель",
        "recipient_name": "Организация-получатель",
        "responsible_person": "Ответственный за поставку",
        "transport_org": "Транспортная организация",
        "ttn_number": "Номер товарно-транспортной накладной",
        "ttn_date": "Дата товарно-транспортной накладной",
        "total_qty_to_release": "Итого: подлежит отпуску",
        "total_qty_released": "Итого: отпущено",
        "total_amount_with_vat": "Итого: сумма с НДС",
        "total_vat": "Итого: сумма НДС",
        "qty_in_words": "Количество прописью",
        "amount_in_words": "Сумма прописью",
        "release_permitted_position": "Отпуск разрешил: должность",
        "release_permitted_name": "Отпуск разрешил: расшифровка подписи",
        "chief_accountant_name": "Главный бухгалтер: расшифровка подписи",
        "released_by_name": "Отпустил: расшифровка подписи",
        "received_by_name": "Запасы получил: расшифровка подписи",
        "poa_number": "По доверенности №",
        "poa_date": "Доверенность от",
        "poa_issued_to": "Доверенность выдана",
        "prices_include_vat": "Цена включает НДС",
    },
}
LINE_LABELS: dict[str, dict[str, str]] = {
    "receipt": {
        "name": "Название",
        "quantity": "Количество",
        "price": "Цена",
        "amount": "Сумма",
        "discount": "Скидка",
        "vat_rate": "Ставка НДС",
        "vat_amount": "Сумма НДС",
        "category_id": "Категория",
    },
    "z2": {
        "line_no": "№ по порядку",
        "name": "Наименование",
        "nomenclature_number": "Номенклатурный номер",
        "unit": "Единица измерения",
        "qty_to_release": "Подлежит отпуску",
        "qty_released": "Отпущено",
        "price": "Цена",
        "amount_with_vat": "Сумма с НДС",
        "vat_amount": "Сумма НДС",
        "vat_rate": "Ставка НДС",
    },
}


# Как показывать поля в интерфейсе (GET /meta, PRD §6.11). Группы идут в порядке показа, поля
# в группе тоже. Вид ввода: text, long_text, money, quantity, integer, date, datetime, bin,
# enum (варианты отдаёт /meta), bool, category и vat_rate (справочники из /categories и
# /vat-rates). Список полей и обязательность берутся из схем и REQUIRED_*, здесь только подача.
InputKind = Literal[
    "text",
    "long_text",
    "money",
    "quantity",
    "integer",
    "date",
    "datetime",
    "bin",
    "enum",
    "bool",
    "category",
    "vat_rate",
]

HEADER_GROUPS: dict[str, dict[str, tuple[str, ...]]] = {
    "receipt": {
        "Чек": (
            "seller_name",
            "seller_bin",
            "rnm",
            "znm",
            "fiscal_sign",
            "receipt_number",
            "issued_at",
            "total",
            "vat_total",
            "discount",
            "payment_method",
        ),
    },
    "z2": {
        "Накладная": (
            "org_name",
            "org_bin",
            "doc_number",
            "doc_date",
            "prices_include_vat",
        ),
        "Участники": (
            "sender_name",
            "recipient_name",
            "responsible_person",
            "transport_org",
            "ttn_number",
            "ttn_date",
        ),
        "Итого": (
            "total_qty_to_release",
            "total_qty_released",
            "total_amount_with_vat",
            "total_vat",
        ),
        "Прописью": ("qty_in_words", "amount_in_words"),
        "Подписи": (
            "release_permitted_position",
            "release_permitted_name",
            "chief_accountant_name",
            "released_by_name",
            "received_by_name",
        ),
        "Доверенность": ("poa_number", "poa_date", "poa_issued_to"),
    },
}

HEADER_INPUT_KINDS: dict[str, dict[str, InputKind]] = {
    "receipt": {
        "seller_name": "text",
        "seller_bin": "bin",
        "rnm": "text",
        "znm": "text",
        "fiscal_sign": "text",
        "receipt_number": "text",
        "issued_at": "datetime",
        "total": "money",
        "vat_total": "money",
        "discount": "money",
        "payment_method": "enum",
    },
    "z2": {
        "org_name": "text",
        "org_bin": "bin",
        "doc_number": "text",
        "doc_date": "date",
        "prices_include_vat": "bool",
        "sender_name": "text",
        "recipient_name": "text",
        "responsible_person": "text",
        "transport_org": "text",
        "ttn_number": "text",
        "ttn_date": "date",
        "total_qty_to_release": "quantity",
        "total_qty_released": "quantity",
        "total_amount_with_vat": "money",
        "total_vat": "money",
        "qty_in_words": "long_text",
        "amount_in_words": "long_text",
        "release_permitted_position": "text",
        "release_permitted_name": "text",
        "chief_accountant_name": "text",
        "released_by_name": "text",
        "received_by_name": "text",
        "poa_number": "text",
        "poa_date": "date",
        "poa_issued_to": "text",
    },
}

LINE_INPUT_KINDS: dict[str, dict[str, InputKind]] = {
    "receipt": {
        "name": "text",
        "quantity": "quantity",
        "price": "money",
        "amount": "money",
        "discount": "money",
        "vat_rate": "vat_rate",
        "vat_amount": "money",
        "category_id": "category",
    },
    "z2": {
        "line_no": "integer",
        "name": "text",
        "nomenclature_number": "text",
        "unit": "text",
        "qty_to_release": "quantity",
        "qty_released": "quantity",
        "price": "money",
        "amount_with_vat": "money",
        "vat_amount": "money",
        "vat_rate": "vat_rate",
    },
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
SOURCE_OCR_LLM = "ocr_llm"
SOURCE_OCR_RULES = "ocr_rules"
SOURCE_QR = "qr"
USER_CONFIDENCE = 1.0
QR_CONFIDENCE = 1.0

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


def _submitted_line(
    doc_type: str, line: BaseModel, position: int
) -> tuple[dict[str, Any], dict[str, str]]:
    """Значения присланной строки по кодам полей и их источники. Недостающее заполняется
    само, с источником computed: количество в строке чека равно 1, номер по порядку
    в З-2 равен позиции."""
    values = line.model_dump(exclude_none=True)
    sources = dict.fromkeys(values, SOURCE_USER)

    if doc_type == "receipt" and "quantity" not in values:
        values["quantity"] = Decimal(1).quantize(_THOUSANDTHS)
        sources["quantity"] = SOURCE_COMPUTED
    if doc_type == "z2" and "line_no" not in values:
        values["line_no"] = position
        sources["line_no"] = SOURCE_COMPUTED

    return values, sources


def _to_columns(doc_type: str, values: Mapping[str, Any]) -> dict[str, Any]:
    columns: dict[str, Any] = dict.fromkeys(LINE_COLUMNS)
    for code, value in values.items():
        columns[CODE_TO_COLUMN[doc_type][code]] = value
    return columns


def new_line_record(doc_type: str, line: BaseModel, position: int) -> LineRecord:
    """Строка, введённая пользователем: всё присланное уверенное и с источником user."""
    values, sources = _submitted_line(doc_type, line, position)

    return LineRecord(
        columns=_to_columns(doc_type, values),
        confidence=dict.fromkeys(values, USER_CONFIDENCE),
        sources=sources,
    )


def recognized_line_record(
    doc_type: str,
    values: Mapping[str, Any],
    confidence: Mapping[str, float],
    sources: Mapping[str, str],
    position: int,
) -> LineRecord:
    """Строка, извлечённая из документа: значения по кодам полей с их уверенностью и
    источником. Недостающее заполняется само, как у введённой вручную: количество в строке
    чека равно 1, номер по порядку в З-2 равен позиции (источник computed)."""
    values = dict(values)
    confidence = dict(confidence)
    sources = dict(sources)

    if doc_type == "receipt" and "quantity" not in values:
        values["quantity"] = Decimal(1).quantize(_THOUSANDTHS)
        sources["quantity"] = SOURCE_COMPUTED
        confidence["quantity"] = USER_CONFIDENCE
    if doc_type == "z2" and "line_no" not in values:
        values["line_no"] = position
        sources["line_no"] = SOURCE_COMPUTED
        confidence["line_no"] = USER_CONFIDENCE

    return LineRecord(_to_columns(doc_type, values), confidence, sources)


def expand_header(
    doc_type: str, stored_fields: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """Все поля шапки типа документа: сохранённые как есть, остальные пустые. У документа
    без типа (загруженный файл, пока тип не выбран) полей нет."""
    model = HEADER_MODELS.get(doc_type)

    if model is None:
        return {}

    return {
        code: stored_fields.get(code) or _empty_field() for code in model.model_fields
    }


def expand_line(
    doc_type: str,
    columns: Mapping[str, Any],
    confidence: Mapping[str, float],
    sources: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    """Все поля строки типа документа по колонкам из базы, с кодами полей из PRD. У документа
    без типа строк нет."""
    if doc_type not in LINE_MODELS:
        return {}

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


REGISTRY_COLUMN_NAMES = (
    "doc_number",
    "doc_date",
    "issued_at",
    "counterparty_name",
    "counterparty_bin",
    "fiscal_sign",
    "total",
    "vat_total",
)


def registry_columns(doc_type: str, stored_fields: Mapping[str, Any]) -> dict[str, Any]:
    """Колонки documents, дублирующие поля ради фильтров и сортировки реестра. Считаются
    из documents.fields при каждой записи и отдельно не меняются."""
    values = {code: item["value"] for code, item in stored_fields.items()}

    match doc_type:
        case "receipt":
            return _receipt_columns(ReceiptFields.model_validate(values))
        case "z2":
            return _z2_columns(Z2Fields.model_validate(values))
        case "unknown":
            return dict.fromkeys(REGISTRY_COLUMN_NAMES)

    raise ValueError(f"неизвестный тип документа: {doc_type}")


# Допустимые переходы статусов (PRD §6.10) как пары (из, в). Событие, которое вызывает
# переход, указано в комментарии; какое событие разрешено из каких статусов, решает
# вызывающий код, а эта таблица не даёт описать переход, которого в PRD нет.
TRANSITIONS: frozenset[tuple[Status, Status]] = frozenset(
    {
        (Status.UPLOADED, Status.PROCESSING),  # обработчик взял задание
        (Status.PROCESSING, Status.NEEDS_REVIEW),  # конвейер завершился
        (Status.PROCESSING, Status.FAILED),  # неустранимая ошибка или исчерпаны повторы
        (Status.PROCESSING, Status.UPLOADED),  # задача возврата вернула в очередь
        (Status.NEEDS_REVIEW, Status.PROCESSING),  # смена типа
        (Status.NEEDS_REVIEW, Status.UPLOADED),  # «Распознать заново»
        (Status.FAILED, Status.UPLOADED),  # «Распознать заново»
        (Status.FAILED, Status.NEEDS_REVIEW),  # «Заполнить вручную»
        (Status.NEEDS_REVIEW, Status.VERIFIED),  # «Подтвердить»
        (Status.VERIFIED, Status.NEEDS_REVIEW),  # «Снять подтверждение»
    }
)


class DocumentNotFoundError(LookupError):
    """Документа нет или он чужой: снаружи это одно и то же (404)."""


class StatusConflictError(Exception):
    """Действие недоступно в текущем статусе документа (409)."""

    def __init__(self, status: Status) -> None:
        super().__init__(unavailable_in_status(status))
        self.status = status


STALE_VERSION_MESSAGE = "Документ изменён в другом окне, обновите страницу"


def unavailable_in_status(status: Status) -> str:
    return f"Действие недоступно в статусе {STATUS_NAMES[status]}"


@dataclass(frozen=True)
class CurrentLine:
    """Строка документа, как она сейчас в базе."""

    id: int
    position: int
    columns: dict[str, Any]
    confidence: dict[str, float]
    sources: dict[str, str]


@dataclass(frozen=True)
class LinePatch:
    """Строка из тела PATCH: id есть у существующей строки, у новой его нет."""

    id: int | None
    model: BaseModel


@dataclass(frozen=True)
class AuditDraft:
    """Запись журнала, которую нужно сделать вместе с изменением."""

    action: str
    field_path: str | None = None
    old_value: Any = None
    new_value: Any = None
    details: Any = None


@dataclass(frozen=True)
class PatchPlan:
    """Что нужно записать в базу по запросу PATCH. Если журнал пуст, менять нечего."""

    fields: dict[str, Any]
    delete_line_ids: list[int]
    update_lines: list[tuple[int, int, LineRecord]]  # (id строки, позиция, значения)
    insert_lines: list[tuple[int, LineRecord]]  # (позиция, значения)
    audit: list[AuditDraft]

    @property
    def changed(self) -> bool:
        return bool(self.audit)


class PatchError(Exception):
    """Ошибки в теле PATCH. errors в формате ошибок валидации FastAPI."""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        super().__init__(f"ошибок в теле запроса: {len(errors)}")
        self.errors = errors


def _validation_errors(
    error: ValidationError, prefix: tuple[str | int, ...]
) -> list[dict[str, Any]]:
    return [
        {"type": item["type"], "loc": prefix + tuple(item["loc"]), "msg": item["msg"]}
        for item in error.errors(
            include_url=False, include_context=False, include_input=False
        )
    ]


def parse_patch(
    doc_type: str,
    fields: Mapping[str, Any] | None,
    lines: list[dict[str, Any]] | None,
    current_line_ids: set[int],
) -> tuple[BaseModel | None, list[LinePatch] | None]:
    """Проверяет поля и строки из тела PATCH по схеме типа документа. Тип известен только
    после чтения документа, поэтому проверка идёт здесь, а не в модели запроса."""
    errors: list[dict[str, Any]] = []
    fields_patch: BaseModel | None = None
    line_patches: list[LinePatch] | None = None

    if fields is not None:
        try:
            fields_patch = HEADER_MODELS[doc_type].model_validate(fields)
        except ValidationError as error:
            errors += _validation_errors(error, ("body", "fields"))

    if lines is not None:
        line_patches = []
        seen_ids: set[int] = set()

        for index, item in enumerate(lines):
            prefix: tuple[str | int, ...] = ("body", "lines", index)
            data = dict(item)
            line_id = data.pop("id", None)

            id_problem = None
            if line_id is not None:
                if (
                    not isinstance(line_id, int)
                    or isinstance(line_id, bool)
                    or line_id < 1
                ):
                    id_problem = "id строки должен быть положительным целым числом"
                elif line_id not in current_line_ids:
                    id_problem = "строка не найдена в этом документе"
                elif line_id in seen_ids:
                    id_problem = "строка указана дважды"
                else:
                    seen_ids.add(line_id)
            if id_problem is not None:
                errors.append(
                    {"type": "value_error", "loc": (*prefix, "id"), "msg": id_problem}
                )

            try:
                model = LINE_MODELS[doc_type].model_validate(data)
            except ValidationError as error:
                errors += _validation_errors(error, prefix)
            else:
                line_patches.append(LinePatch(id=line_id, model=model))

    if errors:
        raise PatchError(errors)

    return fields_patch, line_patches


def _line_value_json(doc_type: str, code: str, value: Any) -> Any:
    """Значение одного поля строки в виде для журнала (JSON)."""
    return (
        LINE_MODELS[doc_type]
        .model_validate({code: value})
        .model_dump(mode="json")[code]
    )


def _line_snapshot(doc_type: str, record: LineRecord | CurrentLine) -> dict[str, Any]:
    """Заполненные поля строки целиком, для записей «строка добавлена» и «удалена»."""
    expanded = expand_line(doc_type, record.columns, record.confidence, record.sources)
    return {
        code: item["value"]
        for code, item in expanded.items()
        if item["value"] is not None
    }


def plan_patch(
    doc_type: str,
    stored_fields: Mapping[str, Any],
    current_lines: list[CurrentLine],
    fields_patch: BaseModel | None,
    line_patches: list[LinePatch] | None,
) -> PatchPlan:
    """Считает, что изменится по PATCH, и какие записи журнала для этого нужны.

    Поля шапки: меняется только то, что прислано и отличается от сохранённого. Прислан null,
    значит поле очищается.
    Строки: присланный список заменяет строки целиком. Строка с id обновляется, без id
    добавляется, отсутствующая в списке удаляется. Присланная строка описывает её состояние
    полностью: значение, которого в ней нет, становится пустым.
    Изменённое значение получает уверенность 1,0 и источник user, неизменённое сохраняет
    прежние. Правка, после которой ничего не отличается, изменением не считается."""
    audit: list[AuditDraft] = []
    new_fields = dict(stored_fields)

    if fields_patch is not None:
        new_json = fields_patch.model_dump(mode="json")
        for code in type(fields_patch).model_fields:
            if code not in fields_patch.model_fields_set:
                continue
            new = new_json[code]
            stored_item = stored_fields.get(code) or {}
            old = stored_item.get("value")
            # Присланное вычисленное значение пользователь принимает как своё: оно
            # закрепляется (источник user, уверенность 1,0) и больше не пересчитывается.
            accepted = (
                new is not None
                and new == old
                and stored_item.get("source") == SOURCE_COMPUTED
            )
            if new == old and not accepted:
                continue
            audit.append(
                AuditDraft(
                    "field_changed",
                    f"fields.{code}",
                    old,
                    new,
                    details={"accepted_computed": True} if accepted else None,
                )
            )
            if new is None:
                new_fields.pop(code, None)
            else:
                new_fields[code] = {
                    "value": new,
                    "confidence": USER_CONFIDENCE,
                    "source": SOURCE_USER,
                }

    delete_ids: list[int] = []
    update_lines: list[tuple[int, int, LineRecord]] = []
    insert_lines: list[tuple[int, LineRecord]] = []

    if line_patches is not None:
        current_by_id = {line.id: line for line in current_lines}
        kept_ids = {patch.id for patch in line_patches if patch.id is not None}

        for line in current_lines:
            if line.id not in kept_ids:
                delete_ids.append(line.id)
                audit.append(
                    AuditDraft(
                        "line_deleted",
                        f"lines[{line.position}]",
                        old_value=_line_snapshot(doc_type, line),
                        details={"line_id": line.id},
                    )
                )

        for position, patch in enumerate(line_patches, start=1):
            values, sources = _submitted_line(doc_type, patch.model, position)

            if patch.id is None:
                record = LineRecord(
                    columns=_to_columns(doc_type, values),
                    confidence=dict.fromkeys(values, USER_CONFIDENCE),
                    sources=sources,
                )
                insert_lines.append((position, record))
                audit.append(
                    AuditDraft(
                        "line_added",
                        f"lines[{position}]",
                        new_value=_line_snapshot(doc_type, record),
                    )
                )
                continue

            old_line = current_by_id[patch.id]
            confidence: dict[str, float] = {}
            new_sources: dict[str, str] = {}
            values_changed = False

            for code, column in CODE_TO_COLUMN[doc_type].items():
                old_value = old_line.columns.get(column)
                new_value = values.get(code)

                # Значение, которое система вычислила сама (ставка НДС строки З-2), не
                # пропадает оттого, что клиент его не прислал: оно не правка пользователя.
                if (
                    new_value is None
                    and old_value is not None
                    and old_line.sources.get(code) == SOURCE_COMPUTED
                ):
                    values[code] = new_value = old_value

                if old_value == new_value:
                    if new_value is not None:
                        if code in old_line.confidence:
                            confidence[code] = old_line.confidence[code]
                        if code in old_line.sources:
                            new_sources[code] = old_line.sources[code]
                    continue

                values_changed = True
                audit.append(
                    AuditDraft(
                        "field_changed",
                        f"lines[{position}].{code}",
                        old_value=_line_value_json(doc_type, code, old_value),
                        new_value=_line_value_json(doc_type, code, new_value),
                        details={"line_id": old_line.id},
                    )
                )
                if new_value is not None:
                    confidence[code] = USER_CONFIDENCE
                    new_sources[code] = sources[code]

            if values_changed or old_line.position != position:
                update_lines.append(
                    (
                        old_line.id,
                        position,
                        LineRecord(
                            columns=_to_columns(doc_type, values),
                            confidence=confidence,
                            sources=new_sources,
                        ),
                    )
                )

        # Порядок оставшихся строк: вставки и удаления его не меняют, а перестановка меняет.
        old_order = [line.id for line in current_lines if line.id in kept_ids]
        new_order = [patch.id for patch in line_patches if patch.id is not None]
        if old_order != new_order:
            audit.append(
                AuditDraft(
                    "field_changed",
                    "lines.order",
                    old_value=old_order,
                    new_value=new_order,
                )
            )

    return PatchPlan(
        fields=new_fields,
        delete_line_ids=delete_ids,
        update_lines=update_lines,
        insert_lines=insert_lines,
        audit=audit,
    )
