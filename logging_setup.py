"""Структурированные логи: JSON по одному объекту на строку в stdout (PRD §9.2).

Модуль ни от чего в проекте не зависит (не импортирует config), поэтому его можно
подключать и из api, и из бота, обработчика и миграций.

Идентификаторы запроса и пользователя хранятся в контексте (ContextVar) и добавляются
в каждую запись автоматически, откуда бы она ни была написана: из async-кода или
из потока пула. Вручную передаются только данные конкретной записи:

    logger.info("Этап завершён", extra={"stage": "ocr", "duration_ms": 41.2})
"""

import contextvars
import json
import logging
import re
import sys
from datetime import UTC, datetime
from typing import Any

# Контекст текущей обработки (запрос, задание очереди). Это один изменяемый словарь, а не
# отдельные переменные: код в потоках пула может дополнять его (например, после
# авторизации), а значения увидит и middleware, и все остальные записи запроса.
log_context: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "log_context", default=None
)

# Поля записи по PRD §9.2. Остальное из extra в лог не попадает.
RECORD_FIELDS = (
    "request_id",
    "user_id",
    "document_id",
    "job_id",
    "telegram_update_id",
    "notification_id",
    "stage",
    "external_service",
    "duration_ms",
)

# Дополнительные поля записи о HTTP-запросе.
HTTP_FIELDS = ("method", "path", "status")

HANDLER_NAME = "json-stdout"

MASK = "***"

# Логгеры, которые на уровне INFO и ниже могут записать секреты: адреса запросов (в адресе
# Telegram Bot API есть токен бота) или SQL с параметрами.
# httpx2 и httpcore2: преемник httpx, его использует TestClient и, возможно, будущий код.
QUIET_LOGGERS = (
    "httpx",
    "httpx2",
    "httpcore",
    "httpcore2",
    "sqlalchemy.engine",
    "sqlalchemy.pool",
    "boto3",
    "botocore",
    "s3transfer",
    "urllib3",
)

_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*")
_BEARER = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+")
_TELEGRAM_URL_TOKEN = re.compile(r"\bbot\d{5,}:[A-Za-z0-9_-]{20,}")
_TELEGRAM_TOKEN = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{30,}")
_URL_PASSWORD = re.compile(r"(://[^/\s:@]*:)[^@\s/]+@")
_KEY_VALUE = re.compile(
    r"""(?ix)
    (\b[\w-]*(?:password|passwd|pwd|secret|token|authorization|api[_-]?key|key)\b)
    (["']?\s*[:=]\s*["']?)
    ([^\s"',;&}]+)
    """
)


def mask_secrets(text: str) -> str:
    """Заменяет на *** пароли, токены и ключи в произвольном тексте.

    Это вторая линия обороны: секреты в лог писать не нужно. Маскирование ловит то, что
    попало случайно, например в тексте исключения от библиотеки.
    """
    text = _JWT.sub(MASK, text)
    text = _BEARER.sub(r"\1 " + MASK, text)
    text = _TELEGRAM_URL_TOKEN.sub("bot" + MASK, text)
    text = _TELEGRAM_TOKEN.sub(MASK, text)
    text = _URL_PASSWORD.sub(r"\1" + MASK + "@", text)
    return _KEY_VALUE.sub(r"\1\2" + MASK, text)


def start_log_context(**fields: Any) -> contextvars.Token[dict[str, Any] | None]:
    """Начинает контекст логов. Возвращённый токен передают в reset_log_context."""
    return log_context.set(dict(fields))


def reset_log_context(token: contextvars.Token[dict[str, Any] | None]) -> None:
    log_context.reset(token)


def bind_log_context(**fields: Any) -> None:
    """Добавляет поля ко всем следующим записям текущей обработки.

    Вне контекста (например, при старте приложения) ничего не делает.
    """
    context = log_context.get()
    if context is not None:
        context.update(fields)


def get_request_id() -> str | None:
    context = log_context.get()
    return context.get("request_id") if context else None


def _timestamp(created: float) -> str:
    moment = datetime.fromtimestamp(created, UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": _timestamp(record.created),
            "level": record.levelname,
            "service": self.service,
            "message": record.getMessage(),
        }

        context = log_context.get() or {}
        for name in (*RECORD_FIELDS, *HTTP_FIELDS):
            value = record.__dict__.get(name, context.get(name))
            if value is not None:
                payload[name] = value

        error = record.__dict__.get("error")
        if record.exc_info and record.exc_info[0] is not None:
            trace = self.formatException(record.exc_info)
            error = f"{error}\n{trace}" if error else trace
        if error:
            payload["error"] = str(error)

        masked = {
            key: mask_secrets(value) if isinstance(value, str) else value
            for key, value in payload.items()
        }
        return json.dumps(masked, ensure_ascii=False, default=str)


def setup_logging(service: str, level: str = "INFO") -> None:
    """Настраивает логи процесса. Безопасно вызывать повторно."""
    numeric_level = logging.getLevelName(level.strip().upper())
    if not isinstance(numeric_level, int):
        numeric_level = logging.INFO

    root = logging.getLogger()
    for handler in list(root.handlers):
        if handler.get_name() == HANDLER_NAME:
            root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    handler.set_name(HANDLER_NAME)
    handler.setFormatter(JsonFormatter(service))
    root.addHandler(handler)
    root.setLevel(numeric_level)

    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    # uvicorn ставит свои обработчики в обычном текстовом формате. Убираем их, чтобы его
    # сообщения (старт, остановка) шли через наш JSON-обработчик. Журнал запросов uvicorn
    # отключён: каждый запрос пишет один раз наш middleware.
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers.clear()
    access_logger.propagate = False
    access_logger.disabled = True
