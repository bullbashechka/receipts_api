"""Конфигурация из переменных окружения.

Модуль общий для сервисов api, bot и worker. При импорте он проверяет обязательные
переменные и, если что-то не так, завершает процесс с понятным сообщением. Так
сервис не успевает принять ни одного запроса с неверной конфигурацией.
"""

import os
import sys
from collections.abc import Mapping
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

load_dotenv()

MIN_JWT_SECRET_LENGTH = 32

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

DEFAULT_TIMEZONE = "Asia/Almaty"

DEFAULT_CONFIDENCE_THRESHOLD = "0.8"

# Допустимые схемы адресов подключения.
_URL_SCHEMES: dict[str, tuple[str, ...]] = {
    "DATABASE_URL": ("postgresql", "postgres"),
    "REDIS_URL": ("redis", "rediss", "unix"),
}

_PASSWORD_HINT = (
    "Если в пароле есть символы @ : / # ?, их нужно закодировать (например, @ → %40) "
    "или взять пароль из букв и цифр"
)


def _url_problem(value: str, schemes: tuple[str, ...]) -> str | None:
    """Описывает, что не так с адресом подключения. Само значение не показывает:
    в нём может быть пароль."""
    try:
        parts = urlsplit(value)
        # ValueError, если порт не число: так выглядит неэкранированный пароль
        _ = parts.port
    except ValueError:
        return f"адрес не разбирается. {_PASSWORD_HINT}"

    if parts.scheme not in schemes:
        options = [f"{s}://" for s in schemes]
        return (
            "адрес должен начинаться с "
            + ", ".join(options[:-1])
            + (f" или {options[-1]}" if len(options) > 1 else options[0])
        )

    if parts.netloc.count("@") > 1:
        return f"в пароле есть символ @. {_PASSWORD_HINT}"

    if parts.scheme != "unix" and not parts.hostname:
        return "в адресе нет имени сервера"

    return None


def validate_env(env: Mapping[str, str]) -> list[str]:
    """Возвращает список всех найденных проблем конфигурации (пустой, если всё хорошо)."""
    errors: list[str] = []

    for name, schemes in _URL_SCHEMES.items():
        value = env.get(name, "").strip()
        if not value:
            errors.append(f"{name} не задана")
        elif (problem := _url_problem(value, schemes)) is not None:
            errors.append(f"{name}: {problem}")

    secret = env.get("JWT_SECRET", "")
    if not secret.strip():
        errors.append("JWT_SECRET не задан или пуст")
    elif len(secret) < MIN_JWT_SECRET_LENGTH:
        errors.append(
            f"JWT_SECRET слишком короткий: длина {len(secret)}, "
            f"нужно не меньше {MIN_JWT_SECRET_LENGTH} символов"
        )

    log_level = env.get("LOG_LEVEL", "INFO").strip().upper()
    if log_level not in LOG_LEVELS:
        errors.append(f"LOG_LEVEL должен быть одним из: {', '.join(LOG_LEVELS)}")

    threshold = env.get("CONFIDENCE_THRESHOLD", DEFAULT_CONFIDENCE_THRESHOLD).strip()
    try:
        threshold_ok = 0 < float(threshold) <= 1
    except ValueError:
        threshold_ok = False
    if not threshold_ok:
        errors.append(
            "CONFIDENCE_THRESHOLD должен быть числом больше 0 и не больше 1, например 0.8"
        )

    timezone = env.get("APP_TIMEZONE", DEFAULT_TIMEZONE).strip()
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        errors.append(
            f"APP_TIMEZONE: неизвестный часовой пояс «{timezone}», "
            "ожидается название из базы IANA, например Asia/Almaty"
        )

    return errors


def format_errors(errors: list[str]) -> str:
    lines = "\n".join(f"  - {error}" for error in errors)
    return (
        "Сервис не запущен: неверная конфигурация.\n"
        f"{lines}\n\n"
        "Задайте значения в файле .env (образец: .env.example) или в переменных окружения.\n"
        "Секрет можно сгенерировать командой: openssl rand -hex 32"
    )


_errors = validate_env(os.environ)
if _errors:
    sys.exit(format_errors(_errors))

API_KEY = os.environ.get("OPENAI_API_KEY", "")

DATABASE_URL = os.environ["DATABASE_URL"].strip()

SECRET_KEY = os.environ["JWT_SECRET"]

REDIS_URL = os.environ["REDIS_URL"].strip()

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").strip().upper()

# Часовой пояс дат документов: дата и время без пояса понимаются в нём.
APP_TIMEZONE = os.environ.get("APP_TIMEZONE", DEFAULT_TIMEZONE).strip()
APP_TZ = ZoneInfo(APP_TIMEZONE)

# Поле с уверенностью ниже порога считается сомнительным и входит в число замечаний
# документа (PRD §6.9).
CONFIDENCE_THRESHOLD = float(
    os.environ.get("CONFIDENCE_THRESHOLD", DEFAULT_CONFIDENCE_THRESHOLD)
)

ACCESS_TOKEN_LIFETIME = 15  # in minutes

REFRESH_TOKEN_LIFETIME = 30  # in days

OPENAI_SERVICE_TIMEOUT = 30  # in seconds

OPENAI_MODEL_NAME = "gpt-4o-mini"
