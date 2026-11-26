"""Тексты сообщений бота (PRD §6.2) и ссылки на веб-приложение.

Сообщения уходят с parse_mode=HTML: всё, что пришло от пользователя или из документов,
экранируется. Ссылки на веб-приложение идут кнопкой только для публичного домена: адреса в
локальной сети Telegram в кнопках не принимает.
"""

import html
import ipaddress
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import urlsplit

import limits
from amounts import format_date, format_money
from config import CONFIDENCE_THRESHOLD, WEB_APP_BASE_URL
from documents import STATUS_NAMES, Status
from excel import TYPE_NAMES
from intake import ERROR_STORAGE, ERROR_UPLOAD_LIMIT, MAX_FILE_BYTES
from models import DocumentOut, FieldValueOut

UNKNOWN_TYPE = "Тип не определён"
EMPTY = "—"

_LIMIT_MB = MAX_FILE_BYTES // (1024 * 1024)
_FORMATS = f"JPG, PNG, HEIC или PDF до {_LIMIT_MB} МБ"

PRIVATE_ONLY = "Бот работает только в личных сообщениях"
NO_FILE = f"Отправьте фото или файл документа: {_FORMATS}. Справка: /help"
LINK_INVALID = (
    "Ссылка недействительна или устарела. Получите новую в веб-приложении: "
    "раздел «Telegram» → «Подключить Telegram»"
)
LINK_TAKEN = (
    "Этот Telegram уже подключён к другому аккаунту. Отправьте /unlink и перейдите по "
    "ссылке ещё раз"
)
LINK_MOVED = "Аккаунт подключён к другому Telegram, этот чат отключён"
INTERNAL_FAILURE = "Не удалось обработать сообщение, отправьте его ещё раз"
NO_DOCUMENTS = "Пока нет документов. Отправьте фото или файл чека или накладной."
ACCEPTED = "Документ принят, распознаю…"
DUPLICATE = "Этот документ уже загружен"
DOWNLOAD_FAILED = "Не удалось получить файл из Telegram, отправьте его ещё раз"
STORAGE_UNAVAILABLE = (
    "Хранилище временно недоступно, отправьте документ ещё раз через несколько минут"
)
FILE_FAILED = "Не удалось обработать файл"
SHEET_GONE = "Этот лист уже присоединён к документу или удалён"
# Имя файла в списке альбома: длинные имена не должны раздуть сообщение за предел Telegram.
_MAX_LABEL = 64
_RETRY_HINT = (
    "Он в статусе «ошибка обработки»: нажмите «Распознать заново» в веб-приложении."
)

_ABOUT = (
    "Это бот для чеков и накладных: отправьте фото или файл, и я распознаю документ и "
    "пришлю результат."
)


def web_url(route: str = "") -> str:
    return f"{WEB_APP_BASE_URL}/ui/{route}"


def document_url(document_id: int) -> str:
    return web_url(f"#/documents/{document_id}")


def links_as_buttons(base_url: str = WEB_APP_BASE_URL) -> bool:
    """Годится ли адрес для inline-кнопки: только публичный домен."""
    host = (urlsplit(base_url).hostname or "").rstrip(".").lower()
    if not host or "." not in host:
        return False
    if host.endswith((".localhost", ".local")):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return True
    return False


def mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:1]}***@{domain}"


def linked(email: str) -> str:
    return (
        f"Telegram подключён к аккаунту {html.escape(mask_email(email))}. "
        "Отправляйте фото или файлы документов"
    )


def unlinked_done(email: str) -> str:
    return (
        f"Telegram отключён от аккаунта {html.escape(mask_email(email))}. Чтобы снова "
        "отправлять документы, подключите его в веб-приложении."
    )


def instruction() -> str:
    """Что делать непривязанному пользователю."""
    return (
        "Чтобы отправлять документы, подключите Telegram в веб-приложении: "
        f"{html.escape(web_url('#/telegram'), quote=False)} → «Подключить Telegram»"
    )


def greeting(is_linked: bool) -> str:
    if not is_linked:
        return f"{_ABOUT}\n\n{instruction()}"
    return (
        f"{_ABOUT}\n\nTelegram подключён: отправьте фото или файл чека или накладной. "
        "Справка: /help"
    )


def help_text() -> str:
    return (
        f"Отправьте фото или файл документа: {_FORMATS}. PDF не больше 10 страниц, "
        "в альбоме до 10 файлов.\n"
        "Совет: отправляйте документы файлом (скрепка → «Файл»): так Telegram не "
        "сжимает изображение и распознавание точнее.\n\n"
        "Команды:\n"
        "/status — последние 5 документов\n"
        "/unlink — отключить этот Telegram\n"
        "/help — эта справка\n\n"
        "Проверка и подтверждение документов в веб-приложении: "
        f"{html.escape(web_url(), quote=False)}"
    )


def duplicate(document_status: str | None) -> str:
    """Ответ на файл, который уже загружен. Ссылку на документ добавляет отправитель."""
    if document_status == Status.FAILED:
        return f"{DUPLICATE}. {_RETRY_HINT}"
    return DUPLICATE


def limit_reason(error: str, retry_after: int) -> str:
    """Отказ по лимиту: для лимита загрузок с временем ожидания."""
    if error == ERROR_UPLOAD_LIMIT:
        return limits.UPLOADS.message.format(wait=limits.wait_text(retry_after))
    return html.escape(error, quote=False)


def rejected(error: str, retry_after: int | None = None) -> str:
    """Ответ на непринятый файл: причина и допустимые форматы. У отказа по лимиту есть
    retry_after, и совет о форматах тут ни при чём."""
    if retry_after is not None:
        return limit_reason(error, retry_after)
    if error == ERROR_STORAGE:
        return STORAGE_UNAVAILABLE
    if error == DOWNLOAD_FAILED:
        return DOWNLOAD_FAILED
    return f"{html.escape(error, quote=False)}. Допустимые форматы: {_FORMATS}"


@dataclass(frozen=True)
class AlbumEntry:
    """Один файл альбома: имя или номер и итог приёма."""

    label: str
    outcome: str  # created, duplicate или rejected
    document_id: int | None = None
    document_status: str | None = None
    error: str | None = None
    retry_after: int | None = None


# Причины отказа, при которых совет о форматах ни при чём, и как они звучат в списке.
_TEMPORARY_REASONS = {
    ERROR_STORAGE: "хранилище временно недоступно, отправьте ещё раз через несколько минут",
    DOWNLOAD_FAILED: "не удалось получить из Telegram, отправьте ещё раз",
    FILE_FAILED: FILE_FAILED,
}


def _short(label: str) -> str:
    if len(label) > _MAX_LABEL:
        label = label[: _MAX_LABEL - 1] + "…"
    return html.escape(label, quote=False)


def _reason(entry: AlbumEntry) -> str:
    error = entry.error or ""
    if entry.retry_after is not None:
        return limit_reason(error, entry.retry_after)
    return _TEMPORARY_REASONS.get(error, html.escape(error, quote=False))


def album(entries: Sequence[AlbumEntry]) -> str:
    """Один ответ на альбом: сколько принято, что уже было и что не принято."""
    created = sum(entry.outcome == "created" for entry in entries)
    parts = [
        f"Документы приняты ({created}), распознаю…"
        if created
        else "Новые документы не приняты."
    ]

    duplicates = []
    for entry in entries:
        if entry.outcome == "duplicate" and entry.document_id is not None:
            line = f"• {_short(entry.label)}: {_link_line(document_url(entry.document_id))}"
            if entry.document_status == Status.FAILED:
                line += f"\n  {_RETRY_HINT}"
            duplicates.append(line)
    if duplicates:
        parts.append("Уже загружены:\n" + "\n".join(duplicates))

    refused = [entry for entry in entries if entry.outcome == "rejected"]
    if refused:
        lines = [f"• {_short(entry.label)}: {_reason(entry)}" for entry in refused]
        parts.append("Не приняты:\n" + "\n".join(lines))
        if any(
            entry.error not in _TEMPORARY_REASONS and entry.retry_after is None
            for entry in refused
        ):
            parts.append(f"Допустимые форматы: {_FORMATS}")

    return "\n\n".join(parts)


_FAILURE_PREFIX = "Не удалось обработать документ"
_RETAKE = (
    "Переснимите документ: ровно, при хорошем освещении, весь лист в кадре, — и "
    "отправьте снова"
)
_FALLBACK = "Распознано в резервном режиме, проверьте все поля"
_FILE_ADVICE = (
    "Совет: отправьте документ файлом (скрепка → «Файл»), а не фото: так Telegram не "
    "сжимает снимок и распознавание точнее."
)
_PARTY = {"receipt": "Продавец", "z2": "Поставщик"}


def result_message(document: DocumentOut) -> str:
    """Сводка о документе в статусе «требует проверки» или сообщение об ошибке обработки.
    Ссылку на карточку добавляет отправитель."""
    if document.status == Status.FAILED:
        return _failure(document)
    return _summary(document)


def _failure(document: DocumentOut) -> str:
    reason = (document.failure_reason or "неизвестная причина").rstrip(".")
    if reason.startswith(_FAILURE_PREFIX):
        # Сбой наших сервисов: причина уже говорит, что делать, снимок ни при чём.
        return html.escape(reason, quote=False)
    return f"{_FAILURE_PREFIX}: {html.escape(reason, quote=False)}. {_RETAKE}"


def _summary(document: DocumentOut) -> str:
    lines = [f"<b>{type_name(document.type)}</b>"]
    if document.type == "unknown":
        lines.append("Тип документа не определён, выберите его в веб-приложении")
    else:
        registry = document.registry
        day = format_date(registry.doc_date) if registry.doc_date else EMPTY
        party = _value(registry.counterparty_name)
        if registry.counterparty_bin:
            party += f" (БИН/ИИН {_value(registry.counterparty_bin)})"
        lines += [
            f"Номер: {_value(registry.doc_number)}",
            f"Дата: {day}",
            f"{_PARTY[document.type]}: {party}",
            f"Итог: {_money(registry.total)}",
            f"НДС: {_money(registry.vat_total)}",
            f"Строк: {len(document.lines)}",
            f"Полей для проверки: {len(_fields_to_review(document))}",
        ]
    lines.append(f"Статус: {STATUS_NAMES[document.status]}")

    if document.fallback_ocr or document.fallback_parse:
        lines.append(_FALLBACK)
    # Сжатое фото из Telegram приходит без имени файла.
    if document.file_name is None and any(page.warnings for page in document.pages):
        lines.append(_FILE_ADVICE)
    return "\n".join(lines)


def _money(value: Decimal | None) -> str:
    return EMPTY if value is None else format_money(value)


def _fields_to_review(document: DocumentOut) -> set[str]:
    """Поля с уверенностью ниже порога (кроме категории) и поля непройденных проверок."""

    def doubtful(prefix: str, fields: Mapping[str, FieldValueOut]) -> set[str]:
        return {
            f"{prefix}.{code}"
            for code, item in fields.items()
            if code != "category_id"
            and item.value is not None
            and item.confidence is not None
            and item.confidence < CONFIDENCE_THRESHOLD
        }

    paths = doubtful("fields", document.fields)
    for line in document.lines:
        paths |= doubtful(f"lines[{line.position}]", line.fields)
    for check in document.checks:
        if check.result == "failed":
            paths |= set(check.fields)
    return paths


def _link_line(url: str) -> str:
    if links_as_buttons():
        return f'<a href="{html.escape(url)}">Открыть в веб-приложении</a>'
    return html.escape(url, quote=False)


def _value(value: object | None) -> str:
    return EMPTY if value in (None, "") else html.escape(str(value), quote=False)


# Как документ называется в вопросе о листе: родительный («лист накладной») и дательный
# («присоединить к накладной») падежи.
_GENITIVE = {"z2": "накладной", "receipt": "чека"}
_DATIVE = {"z2": "накладной", "receipt": "чеку"}


def _named(document: DocumentOut, cases: Mapping[str, str], fallback: str) -> str:
    """«накладной № 0098»: так, как документ подписан на бумаге. Внутренний номер записи
    человеку ничего не говорит, поэтому без номера на бумаге документ называется по дате, а
    без даты просто «накладной»."""
    word = cases.get(document.type, fallback)
    registry = document.registry
    if registry.doc_number:
        return f"{word} № {_value(registry.doc_number)}"
    if registry.doc_date:
        return f"{word} от {format_date(registry.doc_date)}"
    return word


def sheet_message(sheet: DocumentOut, target: DocumentOut) -> str:
    """Сводка листа без шапки: похоже, это продолжение документа target. Приходит ответом
    на сводку target, поэтому над вопросом видна его цитата."""
    title = _named(target, _GENITIVE, "документа")
    if target.registry.doc_number and target.registry.doc_date:
        title += f" от {format_date(target.registry.doc_date)}"
    if target.registry.counterparty_name:
        title += f" ({_value(target.registry.counterparty_name)})"
    return (
        "<b>Второй лист?</b>\n"
        f"Похоже, это второй лист {title}: на нём нет номера, даты и суммы.\n"
        "Присоединить его? Документ распознается заново вместе с этим листом."
    )


def attach_button(sheet_id: int, target: DocumentOut) -> tuple[str, str]:
    """Кнопка-действие «Присоединить»: текст и callback_data (не длиннее 64 байт)."""
    label = _named(target, _DATIVE, "документу")
    return f"Присоединить к {html.unescape(label)}", f"attach:{sheet_id}:{target.id}"


def sheet_attached(target: DocumentOut | None) -> str:
    named = _named(target, _DATIVE, "документу") if target else "документу"
    return f"Лист присоединён к {named}. Распознаю заново и пришлю итог."


def type_name(document_type: str) -> str:
    return TYPE_NAMES.get(document_type, UNKNOWN_TYPE)


def status(documents: Sequence[DocumentOut]) -> str:
    """Список последних документов для /status."""
    if not documents:
        return NO_DOCUMENTS

    entries = []
    for number, document in enumerate(documents, start=1):
        registry = document.registry
        day = format_date(registry.doc_date) if registry.doc_date else EMPTY
        entries.append(
            f"{number}. {type_name(document.type)} № {_value(registry.doc_number)} "
            f"от {day} — {STATUS_NAMES[Status(document.status)]}\n"
            f"{_link_line(document_url(document.id))}"
        )
    return "Последние документы:\n\n" + "\n\n".join(entries)
