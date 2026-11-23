"""Выгрузка в Excel (PRD §6.16): сборка файлов. Без SQL и HTTP, документы приходят
готовыми моделями DocumentOut, а справочники (ставки, категории) словарями.

Суммы и количества это числа с форматом, даты это даты Excel, время чека в APP_TIMEZONE без
смещения. Текст всегда пишется как текст: ячейка, начинающаяся с «=», «+», «-» или «@»,
иначе была бы формулой (название позиции приходит из распознанного документа). Управляющие
символы из текста убираются: openpyxl их не принимает.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from typing import Any
from urllib.parse import quote

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from config import APP_TZ
from documents import (
    HEADER_LABELS,
    HEADER_MODELS,
    LINE_LABELS,
    LINE_MODELS,
)
from models import DocumentOut

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# Форматы ячеек. Код с запятой показывает разряды по правилам языка Excel пользователя
# (в русской версии это пробел: 12 345,00), поэтому «# ##0.00» из PRD пишется так.
MONEY_FORMAT = "#,##0.00"
QUANTITY_FORMAT = "#,##0.###"
DATE_FORMAT = "DD.MM.YYYY"
DATETIME_FORMAT = "DD.MM.YYYY HH:MM"

_QUANTITY_CODES = {
    "quantity",
    "qty_to_release",
    "qty_released",
    "total_qty_to_release",
    "total_qty_released",
}

TYPE_NAMES = {"receipt": "Чек", "z2": "Накладная З-2"}
SOURCE_NAMES = {"web": "Веб", "telegram": "Telegram", "manual": "Ручной ввод"}
PAYMENT_METHODS = {
    "cash": "Наличные",
    "card": "Банковская карта",
    "mixed": "Смешанная",
    "other": "Прочее",
}

_FILE_PREFIX = {"receipt": "Чек", "z2": "З-2"}
_UNSAFE_FILE_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_MAX_FILE_NAME_PART = 80


@dataclass(frozen=True)
class Lookups:
    """Справочники для подстановки названий вместо кодов."""

    rate_names: Mapping[str, str]
    category_names: Mapping[int, str]


def _clean(text: str) -> str:
    return ILLEGAL_CHARACTERS_RE.sub("", text)


def _local(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(APP_TZ).replace(tzinfo=None)


def _put(
    sheet: Worksheet,
    row: int,
    column: int,
    value: Any,
    number_format: str | None = None,
) -> None:
    cell = sheet.cell(row=row, column=column)

    if isinstance(value, bool):
        cell.value = "Да" if value else "Нет"
    elif isinstance(value, str):
        text = _clean(value)
        cell.value = text
        # Всегда строка: «=1+1» не должно вычисляться, когда файл откроют.
        cell.data_type = "s"
    elif isinstance(value, datetime):
        cell.value = _local(value)
        cell.number_format = number_format or DATETIME_FORMAT
    elif isinstance(value, date):
        cell.value = value
        cell.number_format = number_format or DATE_FORMAT
    elif isinstance(value, Decimal | int | float):
        cell.value = value
        if number_format:
            cell.number_format = number_format
    elif value is not None:
        cell.value = _clean(str(value))
        cell.data_type = "s"


def _bold(sheet: Worksheet, row: int, columns: int) -> None:
    for column in range(1, columns + 1):
        cell = sheet.cell(row=row, column=column)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(wrap_text=True, vertical="top")


def _fit_columns(sheet: Worksheet) -> None:
    for column_cells in sheet.columns:
        longest = max(
            (len(str(cell.value)) for cell in column_cells if cell.value is not None),
            default=0,
        )
        letter = get_column_letter(column_cells[0].column)
        sheet.column_dimensions[letter].width = min(max(longest + 2, 10), 60)


def _number_format(code: str, value: Any) -> str | None:
    if isinstance(value, Decimal | float):
        return QUANTITY_FORMAT if code in _QUANTITY_CODES else MONEY_FORMAT
    return None


class _Typed:
    """Значения документа с типами схем (Decimal, date, datetime) вместо JSON-строк."""

    def __init__(self, document: DocumentOut) -> None:
        self.header: dict[str, Any] = dict(
            HEADER_MODELS[document.type].model_validate(
                {code: item.value for code, item in document.fields.items()}
            )
        )
        self.lines: list[dict[str, Any]] = [
            dict(
                LINE_MODELS[document.type].model_validate(
                    {code: item.value for code, item in line.fields.items()}
                )
            )
            for line in document.lines
        ]


def _display(code: str, value: Any, lookups: Lookups) -> Any:
    """Что показать вместо значения: названия вместо кодов справочников."""
    if value is None:
        return None
    if code == "payment_method":
        return PAYMENT_METHODS.get(value, value)
    if code == "vat_rate":
        return lookups.rate_names.get(value, value)
    if code == "category_id":
        return lookups.category_names.get(value, value)
    return value


def document_workbook(document: DocumentOut, lookups: Lookups) -> bytes:
    """Лист «Документ»: сверху пары «название поля, значение» (у З-2 все поля формы), ниже
    таблица строк с заголовками граф."""
    typed = _Typed(document)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Документ"

    row = 1
    for code, label in HEADER_LABELS[document.type].items():
        _put(sheet, row, 1, label)
        sheet.cell(row=row, column=1).font = Font(bold=True)
        value = _display(code, typed.header.get(code), lookups)
        _put(sheet, row, 2, value, _number_format(code, value))
        row += 1

    row += 1
    line_codes = list(LINE_LABELS[document.type])
    headers = (["№"] if document.type == "receipt" else []) + [
        LINE_LABELS[document.type][code] for code in line_codes
    ]
    header_row = row
    for column, title in enumerate(headers, start=1):
        _put(sheet, header_row, column, title)
    _bold(sheet, header_row, len(headers))

    for position, values in enumerate(typed.lines, start=1):
        row += 1
        column = 1
        if document.type == "receipt":
            _put(sheet, row, column, position)
            column += 1
        for code in line_codes:
            value = _display(code, values.get(code), lookups)
            _put(sheet, row, column, value, _number_format(code, value))
            column += 1

    if typed.lines:
        last = get_column_letter(len(headers))
        sheet.auto_filter.ref = f"A{header_row}:{last}{row}"

    _fit_columns(sheet)
    return _to_bytes(workbook)


_DOCUMENT_COLUMNS = (
    "ID",
    "Тип",
    "Номер",
    "Дата",
    "Контрагент",
    "БИН/ИИН",
    "Сумма с НДС",
    "Сумма НДС",
    "Скидка",
    "Способ оплаты",
    "Источник",
    "Дата подтверждения",
)

_POSITION_COLUMNS = (
    "ID документа",
    "Номер документа",
    "Дата документа",
    "Контрагент",
    "№ строки",
    "Наименование",
    "Номенклатурный номер",
    "Единица измерения",
    "Количество",
    "Цена",
    "Скидка",
    "Сумма с НДС",
    "Ставка НДС",
    "Сумма НДС",
    "Категория",
)


def _finish_table(sheet: Worksheet, rows: int, columns: int) -> None:
    _bold(sheet, 1, columns)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(columns)}{max(rows, 1)}"
    _fit_columns(sheet)


def registry_workbook(
    documents: Sequence[DocumentOut],
    lookups: Lookups,
    summary: Sequence[tuple[str, Any]],
) -> bytes:
    """Реестр: листы «Документы» и «Позиции» чистые таблицы, без строк сверху (их можно
    загружать в учётную систему), а пояснения вынесены на лист «Сведения»."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Документы"
    positions = workbook.create_sheet("Позиции")
    info = workbook.create_sheet("Сведения")

    for column, title in enumerate(_DOCUMENT_COLUMNS, start=1):
        _put(sheet, 1, column, title)
    for column, title in enumerate(_POSITION_COLUMNS, start=1):
        _put(positions, 1, column, title)

    position_row = 1
    for row, document in enumerate(documents, start=2):
        typed = _Typed(document)
        registry = document.registry
        is_receipt = document.type == "receipt"

        values = [
            document.id,
            TYPE_NAMES.get(document.type, document.type),
            registry.doc_number,
            registry.doc_date,
            registry.counterparty_name,
            registry.counterparty_bin,
            registry.total,
            registry.vat_total,
            typed.header.get("discount") if is_receipt else None,
            _display("payment_method", typed.header.get("payment_method"), lookups),
            SOURCE_NAMES.get(document.source, document.source),
            document.confirmed_at,
        ]
        for column, value in enumerate(values, start=1):
            _put(sheet, row, column, value, _number_format("", value))

        for position, line in enumerate(typed.lines, start=1):
            position_row += 1
            quantity = line.get("quantity" if is_receipt else "qty_released")
            amount = line.get("amount" if is_receipt else "amount_with_vat")
            line_values = [
                document.id,
                registry.doc_number,
                registry.doc_date,
                registry.counterparty_name,
                position if is_receipt else line.get("line_no"),
                line.get("name"),
                line.get("nomenclature_number"),
                line.get("unit"),
                quantity,
                line.get("price"),
                line.get("discount"),
                amount,
                _display("vat_rate", line.get("vat_rate"), lookups),
                line.get("vat_amount"),
                _display("category_id", line.get("category_id"), lookups),
            ]
            for column, value in enumerate(line_values, start=1):
                code = "quantity" if column == 9 else ""
                _put(
                    positions, position_row, column, value, _number_format(code, value)
                )

    _finish_table(sheet, len(documents) + 1, len(_DOCUMENT_COLUMNS))
    _finish_table(positions, position_row, len(_POSITION_COLUMNS))

    for row, (label, value) in enumerate(summary, start=1):
        _put(info, row, 1, label)
        info.cell(row=row, column=1).font = Font(bold=True)
        _put(info, row, 2, value)
    _fit_columns(info)

    return _to_bytes(workbook)


def _to_bytes(workbook: Workbook) -> bytes:
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _file_part(text: str) -> str:
    cleaned = _UNSAFE_FILE_CHARS.sub("_", text).strip(" ._")
    return cleaned[:_MAX_FILE_NAME_PART]


def document_file_name(document: DocumentOut) -> str:
    """Чек_<номер>_<ГГГГ-ММ-ДД>.xlsx или З-2_…; без номера <тип>_<id>_<дата>.xlsx."""
    prefix = _FILE_PREFIX.get(document.type, document.type)
    day = document.registry.doc_date or _local(document.created_at).date()
    number = _file_part(document.registry.doc_number or "") or str(document.id)
    return f"{prefix}_{number}_{day.isoformat()}.xlsx"


def content_disposition(file_name: str, fallback: str) -> str:
    """Заголовок для вложения: кириллица в имени передаётся через filename* (RFC 5987), а
    filename остаётся ASCII для программ, которые его не понимают."""
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(file_name)}"
