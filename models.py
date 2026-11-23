from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    computed_field,
    field_validator,
)

from documents import (
    STATUS_NAMES,
    ReceiptFields,
    ReceiptLine,
    Status,
    Z2Fields,
    Z2Line,
)


class RefreshIn(BaseModel):
    refresh_token: str


class UserBase(BaseModel):
    email: EmailStr = Field(max_length=100)

    @field_validator("email")
    @classmethod
    def normalized_email(cls, value: str) -> str:
        return value.lower()


class UserRegister(UserBase):
    password: str = Field(min_length=8, max_length=128)


class UserLogin(UserBase):
    password: str = Field(max_length=128)


class UserLoginOut(BaseModel):
    id: int
    password_hash: str


class UserOut(BaseModel):
    id: int
    email: str


class CategoryOut(BaseModel):
    id: int
    name: str


class VatRateOut(BaseModel):
    code: str
    name: str
    percent: Decimal | None
    valid_from: date | None
    valid_to: date | None


class Stat(BaseModel):
    category_name: str | None
    total_expenses: Decimal
    items_count: int


class CategoryIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)


class ItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=200)
    price: Decimal = Field(gt=0)
    category_id: int | None = Field(default=None, gt=0)


class ReceiptIn(BaseModel):
    """Результат разбора текста чека. Нужен llm.py и cache.py до этапа 4."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    shop: str | None = Field(default=None, max_length=200)
    total: Decimal | None = Field(default=None, ge=0)
    purchased_at: AwareDatetime | None = None
    items: list[ItemIn] = Field(min_length=1)


# ItemIn и ReceiptIn остаются только ради llm.py и cache.py: их заменит этап 4.
# Документы вводятся и читаются через модели ниже.


class _DocumentIn(BaseModel):
    """Общее для ввода документа: подтверждение сразу при создании (PRD §6.13)."""

    model_config = ConfigDict(extra="forbid")

    confirm: bool = False
    acknowledged_warnings: list[str] = Field(default_factory=list, max_length=50)


class ReceiptDocumentIn(_DocumentIn):
    type: Literal["receipt"]
    fields: ReceiptFields = Field(default_factory=ReceiptFields)
    lines: list[ReceiptLine] = Field(default_factory=list, max_length=500)


class Z2DocumentIn(_DocumentIn):
    type: Literal["z2"]
    fields: Z2Fields = Field(default_factory=Z2Fields)
    lines: list[Z2Line] = Field(default_factory=list, max_length=500)


class ActionIn(BaseModel):
    """Тело действий над документом без параметров: «Распознать заново», «Заполнить
    вручную». version защищает от действия по устаревшей карточке."""

    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)


class TypeIn(ActionIn):
    """Тело POST /documents/{id}/type. «Не удалось определить» выбрать нельзя: тип нужен,
    чтобы появились поля."""

    type: Literal["receipt", "z2"]


class ConfirmIn(BaseModel):
    """Тело POST /documents/{id}/confirm. acknowledged_warnings это коды замечаний, которые
    пользователь видел в диалоге и принял (отклонение от PRD §6.12, где был флаг)."""

    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)
    acknowledged_warnings: list[str] = Field(default_factory=list, max_length=50)


DocumentIn = Annotated[ReceiptDocumentIn | Z2DocumentIn, Field(discriminator="type")]


class FieldValueOut(BaseModel):
    value: Any
    confidence: float | None
    source: str | None


class LineOut(BaseModel):
    id: int
    position: int
    fields: dict[str, FieldValueOut]


class CheckOut(BaseModel):
    code: str
    result: str
    message: str | None
    fields: list[str]
    details: Any = None


class PageOut(BaseModel):
    page_number: int
    ocr_engine: str | None
    warnings: list[str]


class RegistryOut(BaseModel):
    """Колонки реестра одинаковые для чека и З-2 (PRD §6.15): номер, дата, контрагент (у
    чека продавец, у З-2 организация), БИН/ИИН и суммы."""

    doc_number: str | None
    doc_date: date | None
    counterparty_name: str | None
    counterparty_bin: str | None
    total: Decimal | None
    vat_total: Decimal | None


class DocumentOut(BaseModel):
    id: int
    type: str
    # Кто выбрал тип: system определила система, user выбрал человек (PRD §6.6).
    type_source: str
    status: Status
    source: str
    version: int
    created_at: datetime
    updated_at: datetime
    confirmed_at: datetime | None
    warnings_count: int
    # Исходный файл: у документов ручного ввода его нет, и поля пустые.
    file_name: str | None
    file_format: str | None
    page_count: int | None
    run_number: int
    # Причина статуса «ошибка обработки», на русском; в остальных статусах пусто.
    failure_reason: str | None
    registry: RegistryOut
    fields: dict[str, FieldValueOut]
    lines: list[LineOut]
    checks: list[CheckOut] = Field(default_factory=list)
    pages: list[PageOut] = Field(default_factory=list)

    @computed_field
    @property
    def status_name(self) -> str:
        return STATUS_NAMES[self.status]

    def snapshot(self) -> dict[str, Any]:
        """Документ целиком и только с заполненными полями: для журнала при удалении, чтобы
        удалённый документ можно было восстановить вручную."""

        def filled(fields: dict[str, FieldValueOut]) -> dict[str, Any]:
            return {
                code: item.model_dump()
                for code, item in fields.items()
                if item.value is not None
            }

        return {
            "type": self.type,
            "status": self.status.value,
            "source": self.source,
            "version": self.version,
            "fields": filled(self.fields),
            "lines": [
                {"position": line.position, "fields": filled(line.fields)}
                for line in self.lines
            ],
        }


class DocumentListOut(BaseModel):
    items: list[DocumentOut]
    total_count: int
    # Сколько документов попало бы в Excel с теми же фильтрами, кроме статуса: только
    # проверенные (PRD §6.16). Для подписи кнопки «Реестр в Excel».
    verified_count: int


class UploadResultOut(BaseModel):
    """Итог по одному файлу веб-загрузки (PRD §6.1)."""

    filename: str
    result: Literal["created", "duplicate", "rejected"]
    document_id: int | None
    # Статус существующего документа у дубликата: у документа в «ошибке обработки» интерфейс
    # подсказывает «Распознать заново».
    document_status: str | None
    error: str | None


class AuditEntryOut(BaseModel):
    id: int
    created_at: datetime
    actor: str
    action: str
    field_path: str | None
    old_value: Any
    new_value: Any
    details: Any
    request_id: str | None


class DocumentPatch(BaseModel):
    """Тело PATCH. Поля и строки проверяет documents.parse_patch: схема зависит от типа
    документа, а он известен только после чтения документа."""

    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)
    fields: dict[str, Any] | None = None
    lines: list[dict[str, Any]] | None = Field(default=None, max_length=500)


class DocumentState(BaseModel):
    """Документ под блокировкой: то, что нужно знать до правки."""

    type: str
    type_source: str
    source: str
    file_format: str | None
    status: Status
    version: int
    fields: dict[str, Any]
