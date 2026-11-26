"""Общие объекты приложения: пул соединений с БД, хранилище файлов, очередь, клиенты luna6,
LLM и Telegram, хэшер паролей и зависимость авторизации. Роутеры берут всё отсюда, чтобы не импортировать друг друга."""

import secrets
import time
from typing import Annotated

import psycopg
import redis
from argon2 import PasswordHasher
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import ExpiredSignatureError, InvalidTokenError
from psycopg_pool import ConnectionPool
from redis.backoff import NoBackoff
from redis.retry import Retry

from cache import ParseCache
from config import (
    API_KEY,
    DATABASE_URL,
    LLM_MODEL,
    LLM_TIMEOUT_SECONDS,
    LUNA6_API_KEY,
    LUNA6_API_URL,
    LUNA6_MODEL,
    LUNA6_TIMEOUT_SECONDS,
    OPENAI_BASE_URL,
    REDIS_URL,
    S3_ACCESS_KEY,
    S3_BUCKET,
    S3_ENDPOINT_URL,
    S3_SECRET_KEY,
    TELEGRAM_API_URL,
    TELEGRAM_BOT_TOKEN,
)
from jobs import JobQueue
from llm import LLMClient
from logging_setup import bind_log_context
from luna6 import Luna6Client
from resilience import CircuitBreaker
from security import TokenInfoError, decode_token
from storage import Storage
from telegram import TelegramClient

bearer = HTTPBearer(auto_error=False)

hasher = PasswordHasher()

# Хэш случайного пароля, которого никто не знает. Вход сверяет с ним пароль, если email не
# найден: тогда argon2 отрабатывает ровно один раз, как и для существующего пользователя,
# и по времени ответа нельзя понять, зарегистрирован ли email. Считается тем же hasher,
# поэтому параметры (память, число проходов) совпадают с настоящими хэшами.
DUMMY_PASSWORD_HASH = hasher.hash(secrets.token_urlsafe(32))

# Недоступная база не должна подвешивать запросы: соединения ждут 5 секунд, после этого API
# отвечает 503. Перед выдачей соединение проверяется (после перезапуска базы мёртвые не
# достаются запросам), а переподключения прекращаются через 10 секунд и начинаются заново по
# первому запросу: иначе нарастающая пауза задерживала бы восстановление на минуты.
pool = ConnectionPool(
    DATABASE_URL,
    open=False,
    timeout=5,
    reconnect_timeout=10,
    check=ConnectionPool.check_connection,
    kwargs={"connect_timeout": 5},
)

# Очередь распознавания. Таймауты короткие: недоступный Redis не должен подвешивать загрузку
# файла, а постановка в очередь при сбое просто возвращает False (PRD §6.1). Оборванное
# соединение из пула (Redis перезапустили, сеть моргнула) переустанавливается один раз
# сразу, без пауз.
job_queue = JobQueue(
    redis.Redis.from_url(
        REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=5,
        retry=Retry(NoBackoff(), 1),
        retry_on_error=[redis.ConnectionError],
    )
)

# Автомат защиты luna6: состояние общее для всех процессов через тот же Redis (PRD §7.4).
luna6_breaker = CircuitBreaker("luna6", client=job_queue.client)

luna6_client = Luna6Client(
    api_url=LUNA6_API_URL,
    api_key=LUNA6_API_KEY,
    model=LUNA6_MODEL,
    timeout=LUNA6_TIMEOUT_SECONDS,
    breaker=luna6_breaker,
)

# Разбор полей: OpenAI Chat Completions со своим автоматом защиты и кэшем на 24 часа.
llm_breaker = CircuitBreaker("llm", client=job_queue.client)

llm_client = LLMClient(
    api_key=API_KEY,
    base_url=OPENAI_BASE_URL,
    model=LLM_MODEL,
    timeout=LLM_TIMEOUT_SECONDS,
    breaker=llm_breaker,
)

parse_cache = ParseCache(job_queue.client)

# Telegram Bot API: ответы бота и уведомления о документах идут через один автомат защиты
# (PRD §7.4). Без токена клиент выключен.
telegram_breaker = CircuitBreaker("telegram", client=job_queue.client)

telegram_client = TelegramClient(
    token=TELEGRAM_BOT_TOKEN,
    base_url=TELEGRAM_API_URL,
    breaker=telegram_breaker,
)

storage = Storage(
    endpoint_url=S3_ENDPOINT_URL,
    access_key=S3_ACCESS_KEY,
    secret_key=S3_SECRET_KEY,
    bucket=S3_BUCKET,
)


def wait_for_schema(timeout: float = 120.0) -> None:
    """Миграции выполняет api при запуске: worker и bot ждут, пока появится колонка из
    последней миграции (notifications_outbox.sent_message_id)."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with pool.connection() as conn:
                ready = conn.execute(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = 'notifications_outbox' "
                    "AND column_name = 'sent_message_id'"
                ).fetchone()
            if ready is not None:
                return
        except psycopg.OperationalError:
            pass
        if time.monotonic() > deadline:
            raise RuntimeError("схема базы не готова: миграции не выполнены")
        time.sleep(2.0)


def telegram_enabled() -> bool:
    """Настроен ли Telegram-бот (задан токен)."""
    return telegram_client.enabled


def get_current_user_id(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> int:
    if credentials is None:
        raise HTTPException(status_code=401, detail="нет токена")

    token = credentials.credentials

    try:
        user_id = decode_token(token=token)
    except (ExpiredSignatureError, InvalidTokenError, TokenInfoError):
        raise HTTPException(status_code=401, detail="токен невалидный") from None

    # Зависимость выполняется в потоке пула: контекст общий (словарь), поэтому user_id
    # попадёт во все записи этого запроса, в том числе в итоговую запись middleware.
    bind_log_context(user_id=user_id)

    return user_id
