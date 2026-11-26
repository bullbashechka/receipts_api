"""Автоматические проверки документа (PRD §6.9, задача 2.3).

Здесь нет SQL и HTTP: на входе снимок документа (значения полей и строк с кодами из API),
на выходе список результатов. Читает базу и записывает результаты review.py.

Результат проверки: passed (пройдена), failed (не пройдена) или skipped (не хватает данных),
с текстом на русском и списком связанных полей (пути вида fields.total, lines[2].amount).
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from amounts import bin_is_valid, format_date, format_datetime, format_money
from config import APP_TZ
from documents import (
    CODE_TO_COLUMN,
    HEADER_LABELS,
    HEADER_MODELS,
    LINE_LABELS,
    LINE_MODELS,
    REQUIRED_HEADER,
    REQUIRED_LINE,
    CurrentLine,
    active_vat_rates,
)
from models import VatRateOut
from words import WordsParseError, parse_words

PASSED = "passed"
FAILED = "failed"
SKIPPED = "skipped"

# Допуск сверки сумм: одна копейка (тиын) на документ, а для итогов по строкам на каждую
# строку (PRD §6.9). Количества имеют три знака.
MONEY_TOLERANCE = Decimal("0.01")
QUANTITY_TOLERANCE = Decimal("0.001")

_WHOLE = Decimal(1)

# Документы раньше этой даты считаются ошибкой ввода (PRD §6.9, DATE_RANGE).
DATE_MIN = date(2015, 1, 1)


@dataclass(frozen=True)
class CheckResult:
    code: str
    result: str
    message: str | None = None
    fields: list[str] = field(default_factory=list)
    details: dict[str, Any] | None = None


def _passed(code: str) -> CheckResult:
    return CheckResult(code, PASSED)


def _skipped(code: str, message: str) -> CheckResult:
    return CheckResult(code, SKIPPED, message)


def _failed(
    code: str,
    problems: list[str],
    fields: list[str],
    details: dict[str, Any] | None = None,
) -> CheckResult:
    return CheckResult(code, FAILED, "; ".join(problems), fields, details)


@dataclass(frozen=True)
class Line:
    """Строка документа: значения по кодам полей API, пустые None."""

    position: int
    values: Mapping[str, Any]

    def get(self, code: str) -> Any:
        return self.values.get(code)


@dataclass(frozen=True)
class Snapshot:
    """Документ для проверок: тип, поля шапки и строки с типизированными значениями."""

    doc_type: str
    header: Mapping[str, Any]
    lines: list[Line]

    @property
    def is_receipt(self) -> bool:
        return self.doc_type == "receipt"

    @property
    def quantity_code(self) -> str:
        return "quantity" if self.is_receipt else "qty_released"

    @property
    def amount_code(self) -> str:
        return "amount" if self.is_receipt else "amount_with_vat"

    @property
    def total_code(self) -> str:
        return "total" if self.is_receipt else "total_amount_with_vat"

    @property
    def document_date(self) -> date | None:
        """Дата документа: у чека местная дата момента покупки, у З-2 дата составления."""
        if self.is_receipt:
            issued_at = self.header.get("issued_at")
            return None if issued_at is None else issued_at.astimezone(APP_TZ).date()
        return self.header.get("doc_date")


def header_values(doc_type: str, stored_fields: Mapping[str, Any]) -> dict[str, Any]:
    """Значения шапки с типами схемы (Decimal, datetime, date) из documents.fields."""
    model = HEADER_MODELS[doc_type].model_validate(
        {code: item["value"] for code, item in stored_fields.items()}
    )
    return dict(model)


def line_values(doc_type: str, columns: Mapping[str, Any]) -> dict[str, Any]:
    """Значения строки с типами схемы по колонкам document_lines, коды полей из API."""
    model = LINE_MODELS[doc_type].model_validate(
        {code: columns.get(column) for code, column in CODE_TO_COLUMN[doc_type].items()}
    )
    return dict(model)


def snapshot_of(
    doc_type: str, stored_fields: Mapping[str, Any], lines: list[CurrentLine]
) -> Snapshot:
    return Snapshot(
        doc_type=doc_type,
        header=header_values(doc_type, stored_fields),
        lines=[
            Line(line.position, line_values(doc_type, line.columns)) for line in lines
        ],
    )


def _number(value: Decimal) -> str:
    """Количество или множитель без лишних нулей: 2.000 → «2», 0.347 → «0,347»."""
    return f"{value.normalize():f}".replace(".", ",")


def _line_path(line: Line, code: str) -> str:
    return f"lines[{line.position}].{code}"


@dataclass(frozen=True)
class Missing:
    """Обязательное поле, которое не заполнено."""

    path: str  # fields.total или lines[2].name
    location: tuple[str | int, ...]  # ("fields", "total") или ("lines", 1, "name")
    label: str


def missing_required(snapshot: Snapshot) -> list[Missing]:
    """Незаполненные обязательные поля шапки и строк (PRD §5, колонка «Обяз.»)."""
    doc_type = snapshot.doc_type
    missing = []

    for code in HEADER_MODELS[doc_type].model_fields:
        if code in REQUIRED_HEADER[doc_type] and snapshot.header.get(code) is None:
            missing.append(
                Missing(
                    f"fields.{code}",
                    ("fields", code),
                    HEADER_LABELS[doc_type].get(code, code),
                )
            )

    for line in snapshot.lines:
        for code in LINE_MODELS[doc_type].model_fields:
            if code in REQUIRED_LINE[doc_type] and line.get(code) is None:
                label = LINE_LABELS[doc_type].get(code, code)
                missing.append(
                    Missing(
                        _line_path(line, code),
                        ("lines", line.position - 1, code),
                        f"строка {line.position}: {label}",
                    )
                )

    return missing


@dataclass(frozen=True)
class CheckContext:
    """Всё, что проверкам нужно знать о мире за пределами документа."""

    vat_rates: Sequence[VatRateOut]
    today: date
    duplicate_ids: Sequence[int] = ()
    # Что распознавание узнало о документе: данные QR, чек возврата, несколько документов.
    # У документов ручного ввода его нет.
    recognition: Mapping[str, Any] | None = None

    def rate(self, code: str) -> VatRateOut | None:
        return next((rate for rate in self.vat_rates if rate.code == code), None)


def check_required_fields(snapshot: Snapshot, context: CheckContext) -> CheckResult:
    missing = missing_required(snapshot)

    if not missing:
        return _passed("REQUIRED_FIELDS")

    return _failed(
        "REQUIRED_FIELDS",
        ["Не заполнены обязательные поля: " + ", ".join(m.label for m in missing)],
        [m.path for m in missing],
    )


def _receipt_line_matches(
    quantity: Decimal, price: Decimal, discount: Decimal, amount: Decimal
) -> bool:
    """Касса печатает сумму позиции либо до тиына, либо до целых тенге (весовой товар:
    0,347 кг по 1 299 ₸ это 450,753 ₸). Подходят оба способа округления."""
    expected = quantity * price - discount
    if abs(amount - expected) <= MONEY_TOLERANCE:
        return True
    return amount == expected.quantize(_WHOLE, rounding=ROUND_HALF_UP)


def _receipt_line_problem(line: Line) -> tuple[bool, str | None]:
    """(проверена ли строка, текст ошибки). Строка без количества, цены или суммы не
    проверяется."""
    quantity, price, amount = (
        line.get("quantity"),
        line.get("price"),
        line.get("amount"),
    )
    if quantity is None or price is None or amount is None:
        return False, None

    discount = line.get("discount") or Decimal(0)
    if _receipt_line_matches(quantity, price, discount, amount):
        return True, None

    expected = (quantity * price - discount).quantize(Decimal("0.01"))
    deduction = f" − скидка {format_money(discount)}" if discount else ""
    return True, (
        f"Строка {line.position}: {_number(quantity)} × {format_money(price)}"
        f"{deduction} = {format_money(expected)}, а в строке {format_money(amount)}"
    )


def _z2_line_problem(line: Line, prices_include_vat: bool) -> tuple[bool, str | None]:
    quantity = line.get("qty_released")
    price = line.get("price")
    amount = line.get("amount_with_vat")
    if quantity is None or price is None or amount is None:
        return False, None

    if prices_include_vat:
        base = amount
    elif line.get("vat_amount") is None:
        return False, None
    else:
        base = amount - line.get("vat_amount")

    expected = quantity * price
    if abs(base - expected) <= MONEY_TOLERANCE:
        return True, None

    graph = "в графе 8" if prices_include_vat else "в графе 8 без НДС"
    return True, (
        f"Строка {line.position}: {_number(quantity)} × {format_money(price)} "
        f"= {format_money(expected.quantize(Decimal('0.01')))}, а {graph} "
        f"{format_money(base)}"
    )


def check_line_arithmetic(snapshot: Snapshot, context: CheckContext) -> CheckResult:
    code = "LINE_ARITHMETIC"
    include_vat = snapshot.header.get("prices_include_vat")
    include_vat = True if include_vat is None else include_vat

    evaluated = 0
    problems: list[str] = []
    fields: list[str] = []

    for line in snapshot.lines:
        if snapshot.is_receipt:
            checked, problem = _receipt_line_problem(line)
        else:
            checked, problem = _z2_line_problem(line, include_vat)

        if not checked:
            continue
        evaluated += 1
        if problem is not None:
            problems.append(problem)
            fields.append(_line_path(line, snapshot.amount_code))

    if not evaluated:
        return _skipped(code, "Нет строк с количеством, ценой и суммой")
    if problems:
        return _failed(code, problems, fields)
    return _passed(code)


def _lines_total_receipt(snapshot: Snapshot) -> CheckResult:
    code = "LINES_TOTAL"
    total = snapshot.header.get("total")

    if total is None:
        return _skipped(code, "Итог не указан")
    if not snapshot.lines:
        return _skipped(code, "Нет строк")
    if any(line.get("amount") is None for line in snapshot.lines):
        return _skipped(code, "Не во всех строках указана сумма")

    discount = snapshot.header.get("discount") or Decimal(0)
    lines_sum = sum((line.get("amount") for line in snapshot.lines), Decimal(0))
    expected = lines_sum - discount
    tolerance = MONEY_TOLERANCE * len(snapshot.lines)

    if abs(expected - total) <= tolerance:
        return _passed(code)

    deduction = f" за вычетом скидки {format_money(discount)}" if discount else ""
    return _failed(
        code,
        [
            (
                f"Сумма строк {format_money(lines_sum)}{deduction} равна "
                f"{format_money(expected)}, а итог чека {format_money(total)}"
            )
        ],
        ["fields.total", *(_line_path(line, "amount") for line in snapshot.lines)],
    )


# Итоги З-2 по графам: (итоговое поле, поле строки, номер графы, допуск на строку, деньги ли).
Z2_TOTALS = (
    ("total_qty_to_release", "qty_to_release", 5, QUANTITY_TOLERANCE, False),
    ("total_qty_released", "qty_released", 6, QUANTITY_TOLERANCE, False),
    ("total_amount_with_vat", "amount_with_vat", 8, MONEY_TOLERANCE, True),
    ("total_vat", "vat_amount", 9, MONEY_TOLERANCE, True),
)


def _lines_total_z2(snapshot: Snapshot) -> CheckResult:
    code = "LINES_TOTAL"
    if not snapshot.lines:
        return _skipped(code, "Нет строк")

    evaluated = 0
    problems: list[str] = []
    fields: list[str] = []

    for total_code, line_code, column, unit, is_money in Z2_TOTALS:
        total = snapshot.header.get(total_code)
        values = [line.get(line_code) for line in snapshot.lines]
        if total is None or any(value is None for value in values):
            continue

        evaluated += 1
        lines_sum = sum(values, Decimal(0))
        if abs(lines_sum - total) <= unit * len(values):
            continue

        show = format_money if is_money else _number
        problems.append(
            f"Графа {column}: сумма по строкам {show(lines_sum)}, "
            f"а в строке «Итого» {show(total)}"
        )
        fields.append(f"fields.{total_code}")
        fields += [_line_path(line, line_code) for line in snapshot.lines]

    if not evaluated:
        return _skipped(code, "Нет итогов или значений в строках")
    if problems:
        return _failed(code, problems, fields)
    return _passed(code)


def check_lines_total(snapshot: Snapshot, context: CheckContext) -> CheckResult:
    if snapshot.is_receipt:
        return _lines_total_receipt(snapshot)
    return _lines_total_z2(snapshot)


def check_no_lines(snapshot: Snapshot, context: CheckContext) -> CheckResult:
    if snapshot.lines:
        return _passed("NO_LINES")

    if snapshot.is_receipt:
        return _failed(
            "NO_LINES",
            ["Нет позиций: сумма не попадёт в статистику по категориям"],
            [],
        )
    return _failed("NO_LINES", ["Нет строк"], [])


def check_vat_amount(snapshot: Snapshot, context: CheckContext) -> CheckResult:
    """НДС строки равен сумме с НДС × p / (100 + p), для «без НДС» и «0%» он нулевой.
    У чека ещё «в том числе НДС» равно сумме НДС строк."""
    code = "VAT_AMOUNT"
    evaluated = 0
    problems: list[str] = []
    fields: list[str] = []

    for line in snapshot.lines:
        rate = context.rate(line.get("vat_rate") or "")
        vat_amount = line.get("vat_amount")
        amount = line.get(snapshot.amount_code)
        if rate is None or vat_amount is None or amount is None:
            continue

        percent = rate.percent or Decimal(0)
        expected = (amount * percent / (100 + percent)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        evaluated += 1
        if abs(vat_amount - expected) > MONEY_TOLERANCE:
            problems.append(
                f"Строка {line.position}: НДС по ставке «{rate.name}» с "
                f"{format_money(amount)} это {format_money(expected)}, "
                f"а указано {format_money(vat_amount)}"
            )
            fields.append(_line_path(line, "vat_amount"))

    vat_total = snapshot.header.get("vat_total")
    vats = [line.get("vat_amount") for line in snapshot.lines]
    if (
        snapshot.is_receipt
        and vat_total is not None
        and vats
        and all(vat is not None for vat in vats)
    ):
        evaluated += 1
        lines_vat = sum(vats, Decimal(0))
        if abs(lines_vat - vat_total) > MONEY_TOLERANCE * len(vats):
            problems.append(
                f"НДС по строкам {format_money(lines_vat)}, "
                f"а «в том числе НДС» {format_money(vat_total)}"
            )
            fields.append("fields.vat_total")

    if not evaluated:
        return _skipped(code, "Нет строк с НДС")
    if problems:
        return _failed(code, problems, fields)
    return _passed(code)


def check_vat_rate_date(snapshot: Snapshot, context: CheckContext) -> CheckResult:
    """Ставка каждой строки действует на дату документа по справочнику ставок."""
    code = "VAT_RATE_DATE"
    rated = [line for line in snapshot.lines if line.get("vat_rate")]

    if not rated:
        return _skipped(code, "Нет строк со ставкой НДС")

    on_date = snapshot.document_date
    if on_date is None:
        return _skipped(code, "Нет даты документа")

    active = {rate.code for rate in active_vat_rates(context.vat_rates, on_date)}
    problems = []
    fields = []

    for line in rated:
        rate_code = line.get("vat_rate")
        if rate_code in active:
            continue
        rate = context.rate(rate_code)
        name = rate.name if rate else rate_code
        problems.append(
            f"Строка {line.position}: ставка «{name}» не действует на дату "
            f"{format_date(on_date)}"
        )
        fields.append(_line_path(line, "vat_rate"))

    if problems:
        return _failed(code, problems, fields)
    return _passed(code)


def check_bin_checksum(snapshot: Snapshot, context: CheckContext) -> CheckResult:
    code = "BIN_CHECKSUM"
    bin_code = "seller_bin" if snapshot.is_receipt else "org_bin"
    value = snapshot.header.get(bin_code)

    if value is None:
        return _skipped(code, "БИН/ИИН не указан")
    if bin_is_valid(value):
        return _passed(code)

    return _failed(
        code,
        ["Контрольный разряд БИН/ИИН не сходится: возможно, опечатка в номере"],
        [f"fields.{bin_code}"],
    )


def check_date_range(snapshot: Snapshot, context: CheckContext) -> CheckResult:
    """Дата не раньше 01.01.2015 и не позже завтрашнего дня."""
    code = "DATE_RANGE"
    value = snapshot.document_date

    if value is None:
        return _skipped(code, "Нет даты документа")

    latest = context.today + timedelta(days=1)
    if DATE_MIN <= value <= latest:
        return _passed(code)

    date_code = "issued_at" if snapshot.is_receipt else "doc_date"
    return _failed(
        code,
        [
            (
                f"Дата документа {format_date(value)} вне допустимого диапазона: "
                f"с {format_date(DATE_MIN)} по {format_date(latest)}"
            )
        ],
        [f"fields.{date_code}"],
    )


# Прописью проверяются сумма с НДС и количество по графе 6: (слова, итог, подпись, деньги ли).
_Z2_WORDS = (
    ("amount_in_words", "total_amount_with_vat", "сумму", True),
    ("qty_in_words", "total_qty_released", "количество", False),
)


def check_words_match(snapshot: Snapshot, context: CheckContext) -> CheckResult:
    """Сумма и количество прописью (З-2) равны итогам. Текст, который не разбирается,
    это замечание, а не пропуск: человек должен посмотреть на бланк."""
    code = "WORDS_MATCH"
    evaluated = 0
    problems: list[str] = []
    fields: list[str] = []

    for words_code, total_code, noun, is_money in _Z2_WORDS:
        words = snapshot.header.get(words_code)
        total = snapshot.header.get(total_code)
        if words is None:
            continue

        try:
            parsed = parse_words(words)
        except WordsParseError:
            evaluated += 1
            problems.append(f"Не удалось разобрать {noun} прописью")
            fields.append(f"fields.{words_code}")
            continue

        if total is None:
            continue

        evaluated += 1
        unit = MONEY_TOLERANCE if is_money else QUANTITY_TOLERANCE
        if abs(parsed - total) > unit:
            show = format_money if is_money else _number
            problems.append(
                f"{noun.capitalize()} прописью {show(parsed)} не совпадает "
                f"с итогом {show(total)}"
            )
            fields += [f"fields.{words_code}", f"fields.{total_code}"]

    if not evaluated:
        return _skipped(code, "Нет суммы или количества прописью")
    if problems:
        return _failed(code, problems, fields)
    return _passed(code)


_QR_FIELDS = ("fiscal_sign", "rnm", "total", "issued_at")


def _qr_differences(
    snapshot: Snapshot, data: Mapping[str, Any]
) -> list[tuple[str, str]]:
    """Поля, значение которых расходится с QR: пары (код, значение из QR для показа)."""
    differences = []

    for code in _QR_FIELDS:
        wanted = data.get(code)
        have = snapshot.header.get(code)
        if wanted is None or have is None:
            continue

        if code in ("fiscal_sign", "rnm"):
            same = _same_digits(str(have), str(wanted))
            shown = str(wanted)
        elif code == "total":
            same = abs(have - Decimal(wanted)) <= MONEY_TOLERANCE
            shown = format_money(Decimal(wanted))
        else:
            expected = datetime.fromisoformat(wanted)
            same = _minute(have) == _minute(expected)
            shown = format_datetime(expected)

        if not same:
            differences.append((code, shown))

    return differences


def _same_digits(a: str, b: str) -> bool:
    return a.replace(" ", "").lstrip("0") == b.replace(" ", "").lstrip("0")


def _minute(moment: datetime) -> datetime:
    return moment.astimezone(APP_TZ).replace(second=0, microsecond=0)


def check_qr_match(snapshot: Snapshot, context: CheckContext) -> CheckResult:
    """Данные QR-кода оператора фискальных данных против полей чека (PRD §6.8). Значение из
    QR при распознавании заменяет прочитанное с фото, поэтому проверка не проходит, только
    если человек потом вписал другое."""
    code = "QR_MATCH"
    qr = (context.recognition or {}).get("qr")

    if qr is None:
        return _skipped(code, "Сверка с QR-кодом недоступна")

    status = qr.get("status")
    if status == "unreadable":
        return _skipped(code, "QR-код найден, но не прочитан")
    if status == "multiple":
        return _skipped(code, "Найдено несколько QR-кодов чека, сверка невозможна")
    if status != "read":
        return _skipped(code, "QR-код не найден")

    labels = HEADER_LABELS["receipt"]
    differences = _qr_differences(snapshot, qr.get("data", {}))
    if differences:
        problems = [
            f"{labels[field]}: в QR-коде {shown}" for field, shown in differences
        ]
        return _failed(
            code,
            ["Значение расходится с QR-кодом. " + "; ".join(problems)],
            [f"fields.{field}" for field, _ in differences],
            {"qr": qr.get("data", {})},
        )

    replaced = [labels[field] for field in qr.get("replaced", {}) if field in labels]
    if replaced:
        return CheckResult(
            code, PASSED, "Значения заменены данными QR: " + ", ".join(replaced)
        )
    return _passed(code)


def check_return_receipt(snapshot: Snapshot, context: CheckContext) -> CheckResult:
    """Чек возврата: его сумма попадёт в расходы, и человек должен это принять."""
    code = "RETURN_RECEIPT"
    if (context.recognition or {}).get("is_return"):
        return _failed(
            code, ["Это чек возврата, его сумма будет учтена как расход"], []
        )
    return _passed(code)


def check_multiple_documents(snapshot: Snapshot, context: CheckContext) -> CheckResult:
    """На страницах похоже несколько документов: поля могли смешаться."""
    code = "MULTIPLE_DOCUMENTS"
    if (context.recognition or {}).get("multiple_documents"):
        return _failed(
            code,
            ["Похоже, в файле несколько документов, загрузите их по отдельности"],
            [],
        )
    return _passed(code)


def _can_look_for_duplicates(snapshot: Snapshot) -> bool:
    """Есть ли у документа то, по чему его сравнивают с другими (см. db._DUPLICATE_MATCH)."""
    header = snapshot.header
    if snapshot.is_receipt:
        if header.get("fiscal_sign") is not None:
            return True
        keys = ("seller_bin", "receipt_number", "issued_at", "total")
        return all(header.get(key) is not None for key in keys)

    return (
        header.get("doc_number") is not None
        and header.get("doc_date") is not None
        and any(
            header.get(k) is not None for k in ("org_bin", "org_name", "sender_name")
        )
    )


def check_duplicate(snapshot: Snapshot, context: CheckContext) -> CheckResult:
    """Похоже на более ранний документ того же пользователя. Не блокирует подтверждение:
    человек сам решает, что это не ошибка (например, два одинаковых чека за день)."""
    code = "DUPLICATE"

    if not _can_look_for_duplicates(snapshot):
        return _skipped(code, "Недостаточно данных для поиска дубликатов")
    if not context.duplicate_ids:
        return _passed(code)

    numbers = ", ".join(f"№{document_id}" for document_id in context.duplicate_ids)
    return _failed(
        code,
        [f"Похоже на дубликат документа {numbers}"],
        [],
        {"document_ids": list(context.duplicate_ids)},
    )


Check = Callable[[Snapshot, CheckContext], CheckResult]

_COMMON: list[Check] = [
    check_required_fields,
    check_line_arithmetic,
    check_lines_total,
    check_no_lines,
    check_vat_amount,
    check_vat_rate_date,
    check_bin_checksum,
]

# Названия проверок для списка в карточке: у пройденной проверки текста нет, показывается название.
# Непройденная и пропущенная проверки показывают собственный текст результата.
CHECK_NAMES: dict[str, str] = {
    "REQUIRED_FIELDS": "Обязательные поля заполнены",
    "LINE_ARITHMETIC": "Количество × цена = сумма строки",
    "LINES_TOTAL": "Сумма строк совпадает с итогом",
    "NO_LINES": "Строки извлечены",
    "VAT_AMOUNT": "НДС посчитан верно",
    "VAT_RATE_DATE": "Ставка НДС действует на дату документа",
    "BIN_CHECKSUM": "Контрольный разряд БИН/ИИН верен",
    "QR_MATCH": "Совпадает с QR-кодом ОФД",
    "WORDS_MATCH": "Сумма прописью совпадает с итогом",
    "DATE_RANGE": "Дата в допустимых пределах",
    "DUPLICATE": "Дубликатов нет",
    "RETURN_RECEIPT": "Это не чек возврата",
    "MULTIPLE_DOCUMENTS": "В файле один документ",
}

CHECKS: dict[str, list[Check]] = {
    "receipt": [
        *_COMMON,
        check_qr_match,
        check_date_range,
        check_duplicate,
        check_return_receipt,
        check_multiple_documents,
    ],
    "z2": [
        *_COMMON,
        check_words_match,
        check_date_range,
        check_duplicate,
        check_multiple_documents,
    ],
}


def run_checks(snapshot: Snapshot, context: CheckContext) -> list[CheckResult]:
    return [check(snapshot, context) for check in CHECKS[snapshot.doc_type]]


def count_doubtful(
    stored_fields: Mapping[str, Any], lines: list[CurrentLine], threshold: float
) -> int:
    """Сомнительные поля: с уверенностью ниже порога (PRD §6.9). Пустые поля не считаются."""
    doubtful = sum(
        1
        for item in stored_fields.values()
        if item.get("value") is not None
        and item.get("confidence") is not None
        and item["confidence"] < threshold
    )
    # Категория это мнение модели, а не прочитанное значение: сомнение в ней видно в
    # карточке, но замечанием не считается и подтверждению не мешает.
    doubtful += sum(
        1
        for line in lines
        for code, confidence in line.confidence.items()
        if code != "category_id" and confidence is not None and confidence < threshold
    )
    return doubtful
