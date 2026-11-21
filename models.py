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


class ItemOut(BaseModel):
    name: str
    price: Decimal
    category_name: str | None


class ReceiptBase(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    shop: str | None = Field(default=None, max_length=200)
    total: Decimal | None = Field(default=None, ge=0)
    purchased_at: AwareDatetime | None = None


class ReceiptIn(ReceiptBase):
    items: list[ItemIn] = Field(min_length=1)


class ReceiptPatch(ReceiptBase):
    items: list[ItemIn] | None = Field(min_length=1, default=None)

    @field_validator("items", "purchased_at")
    @classmethod
    def not_null_fields(cls, value):
        if value is None:
            raise ValueError("поле не может быть пустым")
        return value


class ReceiptOut(BaseModel):
    id: int
    shop: str | None
    total: Decimal | None
    purchased_at: datetime
    items: list[ItemOut]

    @computed_field
    @property
    def calculated_total(self) -> Decimal:
        return sum((item.price for item in self.items), Decimal(0))

    @computed_field
    @property
    def discrepancy(self) -> Decimal | None:
        if self.total is None:
            return None

        return self.calculated_total - self.total


class ReceiptTextIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=10, max_length=5000)


# ItemIn и ReceiptIn остаются только ради llm.py и cache.py: их заменит этап 4.
# Документы вводятся и читаются через модели ниже.


class ReceiptDocumentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["receipt"]
    fields: ReceiptFields = Field(default_factory=ReceiptFields)
    lines: list[ReceiptLine] = Field(default_factory=list, max_length=500)


class Z2DocumentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["z2"]
    fields: Z2Fields = Field(default_factory=Z2Fields)
    lines: list[Z2Line] = Field(default_factory=list, max_length=500)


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


class PageOut(BaseModel):
    page_number: int
    ocr_engine: str | None
    warnings: list[str]


class DocumentOut(BaseModel):
    id: int
    type: str
    status: Status
    source: str
    version: int
    created_at: datetime
    updated_at: datetime
    confirmed_at: datetime | None
    warnings_count: int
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
    status: Status
    version: int
    fields: dict[str, Any]
