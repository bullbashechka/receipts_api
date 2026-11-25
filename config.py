"""Конфигурация из переменных окружения.

Модуль общий для сервисов api, bot и worker. При импорте он проверяет обязательные
переменные и, если что-то не так, завершает процесс с понятным сообщением. Так
сервис не успевает принять ни одного запроса с неверной конфигурацией.
"""

import ipaddress
import os
import re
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

DEFAULT_WORKER_CONCURRENCY = "2"
MAX_WORKER_CONCURRENCY = 32

# Правила имён бакетов S3: 3-63 символа, строчные латинские буквы, цифры, дефис и точка.
_BUCKET_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")

# Допустимые схемы адресов подключения.
_URL_SCHEMES: dict[str, tuple[str, ...]] = {
    "DATABASE_URL": ("postgresql", "postgres"),
    "REDIS_URL": ("redis", "rediss", "unix"),
    "S3_ENDPOINT_URL": ("http", "https"),
}

DEFAULT_TESSERACT_LANGS = "rus+kaz+eng"
_TESSERACT_LANGS = re.compile(r"[A-Za-z0-9_]+(\+[A-Za-z0-9_]+)*")

DEFAULT_WEB_APP_BASE_URL = "http://localhost:8000"
DEFAULT_TELEGRAM_API_URL = "https://api.telegram.org"
DEFAULT_METRICS_PORT = "9100"

# Токен бота попадает в адрес запроса, поэтому в нём нет пробелов и слэшей.
_BOT_TOKEN = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")
_BOT_USERNAME = re.compile(r"[A-Za-z0-9_]+")

# Числа секунд этапа 4 и их значения по умолчанию (PRD §6.5, §6.7, решение о бюджете времени:
# распознавание и разбор получают по 45 секунд на документ, потом включается резервный
# компонент).
_POSITIVE_NUMBERS = {
    "LUNA6_TIMEOUT_SECONDS": "20",
    "LLM_TIMEOUT_SECONDS": "30",
    "OCR_BUDGET_SECONDS": "45",
    "PARSE_BUDGET_SECONDS": "45",
}

# Обязательные строки без своих правил разбора.
_REQUIRED_TEXT = ("S3_ACCESS_KEY", "S3_SECRET_KEY")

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


Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_networks(value: str) -> tuple[Network, ...]:
    """Адреса и сети через запятую. ValueError, если какая-то часть не разбирается."""
    return tuple(
        ipaddress.ip_network(part.strip(), strict=False)
        for part in value.split(",")
        if part.strip()
    )


def validate_env(env: Mapping[str, str]) -> list[str]:
    """Возвращает список всех найденных проблем конфигурации (пустой, если всё хорошо)."""
    errors: list[str] = []

    for name, schemes in _URL_SCHEMES.items():
        value = env.get(name, "").strip()
        if not value:
            errors.append(f"{name} не задана")
        elif (problem := _url_problem(value, schemes)) is not None:
            errors.append(f"{name}: {problem}")

    for name in _REQUIRED_TEXT:
        if not env.get(name, "").strip():
            errors.append(f"{name} не задан")

    bucket = env.get("S3_BUCKET", "").strip()
    if not bucket:
        errors.append("S3_BUCKET не задан")
    elif not _BUCKET_NAME.fullmatch(bucket):
        errors.append(
            "S3_BUCKET: имя бакета из 3-63 символов, строчные латинские буквы, цифры, "
            "дефис и точка"
        )

    concurrency = env.get("WORKER_CONCURRENCY", DEFAULT_WORKER_CONCURRENCY).strip()
    if not (
        concurrency.isdecimal() and 1 <= int(concurrency) <= MAX_WORKER_CONCURRENCY
    ):
        errors.append(
            f"WORKER_CONCURRENCY должен быть целым числом от 1 до {MAX_WORKER_CONCURRENCY}"
        )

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

    # Распознавание (этап 4). Пустое значение означает «по умолчанию»; luna6 без адреса,
    # ключа или модели не используется, и OCR сразу идёт через Tesseract.
    for name, default in _POSITIVE_NUMBERS.items():
        value = env.get(name, "").strip() or default
        try:
            number_ok = 0 < float(value) < float("inf")
        except ValueError:
            number_ok = False
        if not number_ok:
            errors.append(f"{name} должен быть положительным числом секунд")

    errors += _telegram_problems(env)

    try:
        parse_networks(env.get("TRUSTED_PROXIES", ""))
    except ValueError:
        errors.append(
            "TRUSTED_PROXIES: адреса и сети через запятую, например 10.0.0.5 или "
            "172.18.0.0/16"
        )

    for name in ("LUNA6_API_URL", "OPENAI_BASE_URL"):
        value = env.get(name, "").strip()
        if value and (problem := _url_problem(value, ("http", "https"))) is not None:
            errors.append(f"{name}: {problem}")

    langs = env.get("TESSERACT_LANGS", "").strip() or DEFAULT_TESSERACT_LANGS
    if not _TESSERACT_LANGS.fullmatch(langs):
        errors.append("TESSERACT_LANGS: коды языков через плюс, например rus+kaz+eng")

    return errors


def _telegram_problems(env: Mapping[str, str]) -> list[str]:
    """Настройки Telegram-бота (этап 6). Без токена бот не используется."""
    errors: list[str] = []

    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    username = env.get("TELEGRAM_BOT_USERNAME", "").strip().removeprefix("@")
    if token and not _BOT_TOKEN.fullmatch(token):
        # Само значение не показываем: это секрет.
        errors.append(
            "TELEGRAM_BOT_TOKEN: ожидается токен вида 123456:ABC-def, который выдаёт BotFather"
        )
    if token and not username:
        errors.append("TELEGRAM_BOT_USERNAME не задан: он нужен для ссылок привязки")
    elif username and not _BOT_USERNAME.fullmatch(username):
        errors.append(
            "TELEGRAM_BOT_USERNAME: имя бота из латинских букв, цифр и подчёркиваний"
        )

    for name in ("WEB_APP_BASE_URL", "TELEGRAM_API_URL"):
        value = env.get(name, "").strip()
        if value and (problem := _url_problem(value, ("http", "https"))) is not None:
            errors.append(f"{name}: {problem}")

    port = env.get("METRICS_PORT", "").strip() or DEFAULT_METRICS_PORT
    if not (port.isdecimal() and 1 <= int(port) <= 65535):
        errors.append("METRICS_PORT должен быть номером порта от 1 до 65535")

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

# Хранилище исходных файлов и страниц (MinIO или другой S3-совместимый сервис).
S3_ENDPOINT_URL = os.environ["S3_ENDPOINT_URL"].strip()
S3_ACCESS_KEY = os.environ["S3_ACCESS_KEY"].strip()
S3_SECRET_KEY = os.environ["S3_SECRET_KEY"].strip()
S3_BUCKET = os.environ["S3_BUCKET"].strip()

# Сколько документов один экземпляр worker обрабатывает одновременно.
WORKER_CONCURRENCY = int(
    os.environ.get("WORKER_CONCURRENCY", DEFAULT_WORKER_CONCURRENCY)
)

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


def _text(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


# Основной OCR: модель luna6 по OpenAI-совместимому API (PRD §6.5). Без адреса, ключа и
# имени модели она не используется.
LUNA6_API_URL = _text("LUNA6_API_URL")
LUNA6_API_KEY = _text("LUNA6_API_KEY")
LUNA6_MODEL = _text("LUNA6_MODEL")
LUNA6_TIMEOUT_SECONDS = float(_text("LUNA6_TIMEOUT_SECONDS", "20"))

# Резервный OCR: Tesseract. TESSERACT_CMD нужен, если исполняемого файла нет в PATH.
TESSERACT_LANGS = _text("TESSERACT_LANGS", DEFAULT_TESSERACT_LANGS)
TESSERACT_CMD = _text("TESSERACT_CMD")

# Разбор полей: OpenAI Chat Completions (PRD §6.7).
OPENAI_BASE_URL = _text("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
LLM_MODEL = _text("LLM_MODEL", "gpt-4o-mini")
LLM_TIMEOUT_SECONDS = float(_text("LLM_TIMEOUT_SECONDS", "30"))

# Бюджет времени на документ: когда он исчерпан, сразу включается резервный компонент.
OCR_BUDGET_SECONDS = float(_text("OCR_BUDGET_SECONDS", "45"))
PARSE_BUDGET_SECONDS = float(_text("PARSE_BUDGET_SECONDS", "45"))

# Telegram-бот (этап 6). Без токена бот не запускается, а подключение в вебе скрыто.
TELEGRAM_BOT_TOKEN = _text("TELEGRAM_BOT_TOKEN")
TELEGRAM_BOT_USERNAME = _text("TELEGRAM_BOT_USERNAME").removeprefix("@")
TELEGRAM_API_URL = _text("TELEGRAM_API_URL", DEFAULT_TELEGRAM_API_URL).rstrip("/")
# Адрес веб-приложения для ссылок в сообщениях бота.
WEB_APP_BASE_URL = _text("WEB_APP_BASE_URL", DEFAULT_WEB_APP_BASE_URL).rstrip("/")
# Прокси, чьему заголовку X-Forwarded-For верят лимиты запросов (этап 7).
TRUSTED_PROXIES = parse_networks(_text("TRUSTED_PROXIES"))
# Порт /health сервиса bot (и метрик, этап 8).
METRICS_PORT = int(_text("METRICS_PORT", DEFAULT_METRICS_PORT))
