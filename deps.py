"""Общие объекты приложения: пул соединений с БД, хранилище файлов, хэшер паролей, клиент
LLM и зависимость авторизации. Роутеры берут всё отсюда, чтобы не импортировать друг друга."""

import secrets
from typing import Annotated

import redis
from argon2 import PasswordHasher
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import ExpiredSignatureError, InvalidTokenError
from psycopg_pool import ConnectionPool
from redis.backoff import NoBackoff
from redis.retry import Retry

from config import (
    API_KEY,
    DATABASE_URL,
    OPENAI_SERVICE_TIMEOUT,
    REDIS_URL,
    S3_ACCESS_KEY,
    S3_BUCKET,
    S3_ENDPOINT_URL,
    S3_SECRET_KEY,
)
from jobs import JobQueue
from llm import LLMClient
from logging_setup import bind_log_context
from security import TokenInfoError, decode_token
from storage import Storage

bearer = HTTPBearer(auto_error=False)

hasher = PasswordHasher()

# Хэш случайного пароля, которого никто не знает. Вход сверяет с ним пароль, если email не
# найден: тогда argon2 отрабатывает ровно один раз, как и для существующего пользователя,
# и по времени ответа нельзя понять, зарегистрирован ли email. Считается тем же hasher,
# поэтому параметры (память, число проходов) совпадают с настоящими хэшами.
DUMMY_PASSWORD_HASH = hasher.hash(secrets.token_urlsafe(32))

pool = ConnectionPool(DATABASE_URL, open=False)

llm_client = LLMClient(API_KEY, OPENAI_SERVICE_TIMEOUT)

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

storage = Storage(
    endpoint_url=S3_ENDPOINT_URL,
    access_key=S3_ACCESS_KEY,
    secret_key=S3_SECRET_KEY,
    bucket=S3_BUCKET,
)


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
