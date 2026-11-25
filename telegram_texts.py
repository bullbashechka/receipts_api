"""Тексты сообщений бота (PRD §6.2) и ссылки на веб-приложение.

Сообщения уходят с parse_mode=HTML: всё, что пришло от пользователя или из документов,
экранируется. Ссылки на веб-приложение идут кнопкой только для публичного домена: адреса в
локальной сети Telegram в кнопках не принимает.
"""

import html
import ipaddress
from collections.abc import Sequence
from urllib.parse import urlsplit

from amounts import format_date
from config import WEB_APP_BASE_URL
from documents import STATUS_NAMES, Status
from excel import TYPE_NAMES
from intake import ERROR_STORAGE, MAX_FILE_BYTES
from models import DocumentOut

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


def rejected(error: str) -> str:
    """Ответ на непринятый файл: причина и допустимые форматы."""
    if error == ERROR_STORAGE:
        return STORAGE_UNAVAILABLE
    if error == DOWNLOAD_FAILED:
        return DOWNLOAD_FAILED
    return f"{html.escape(error, quote=False)}. Допустимые форматы: {_FORMATS}"


def _link_line(url: str) -> str:
    if links_as_buttons():
        return f'<a href="{html.escape(url)}">Открыть в веб-приложении</a>'
    return html.escape(url, quote=False)


def _value(value: object | None) -> str:
    return EMPTY if value in (None, "") else html.escape(str(value), quote=False)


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
