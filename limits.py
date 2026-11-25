"""Ограничение частоты запросов (PRD §7.10): общее для API и бота.

Счётчики фиксированного окна лежат в Redis, ключ `rl:<лимит>:<субъект>`, окно отсчитывается
от первого действия. Место в лимите берётся заранее (`take`) и возвращается (`release`),
если действие не состоялось: вход прошёл, файл не принят. Так пачка одновременных запросов
не проскочит мимо счётчика. Без Redis лимиты не применяются, событие пишется в лог.
"""

import logging
import math
from dataclasses import dataclass

import redis
from fastapi import Request

from deps import job_queue

logger = logging.getLogger(__name__)

PREFIX = "rl:"

_TOO_MANY = "Слишком много запросов, повторите через {wait}"


@dataclass(frozen=True)
class Limit:
    name: str
    max: int
    window: int
    # Текст отказа, `{wait}` заменяется на «5 минут».
    message: str = _TOO_MANY


# Вход: неудачные попытки на пару IP + email и все попытки с одного IP.
LOGIN_PAIR = Limit("login_pair", 5, 60)
LOGIN_IP = Limit("login_ip", 20, 60)
REGISTER_IP = Limit("register_ip", 10, 60 * 60)


class RateLimited(Exception):
    """Лимит исчерпан: действие не выполняется, повторить можно через retry_after секунд."""

    def __init__(self, detail: str, retry_after: int) -> None:
        super().__init__(detail)
        self.detail = detail
        self.retry_after = retry_after


def take(limit: Limit, subject: object) -> None:
    """Берёт одно действие из лимита. RateLimited, если окно уже заполнено: тогда счётчик
    не растёт."""
    key = _key(limit, subject)
    try:
        pipe = job_queue.client.pipeline()
        pipe.set(key, 0, nx=True, ex=limit.window)
        pipe.incr(key)
        pipe.pttl(key)
        _, used, ttl_ms = pipe.execute()
        if ttl_ms < 0:
            # Ключ без срока (чего быть не должно) запер бы пользователя навсегда.
            job_queue.client.expire(key, limit.window)
            ttl_ms = limit.window * 1000
        if used <= limit.max:
            return
        job_queue.client.decr(key)
    except redis.RedisError:
        _skipped()
        return

    retry_after = max(math.ceil(ttl_ms / 1000), 1)
    raise RateLimited(limit.message.format(wait=wait_text(retry_after)), retry_after)


def release(limit: Limit, subject: object) -> None:
    """Возвращает взятое действие: оно не состоялось."""
    key = _key(limit, subject)
    try:
        pipe = job_queue.client.pipeline()
        pipe.decr(key)
        pipe.pttl(key)
        _, ttl_ms = pipe.execute()
        if ttl_ms < 0:
            # Окно уже кончилось, и decr создал ключ без срока.
            job_queue.client.delete(key)
    except redis.RedisError:
        _skipped()


def client_ip(request: Request) -> str:
    """Адрес клиента из соединения."""
    return request.client.host if request.client else "unknown"


def wait_text(seconds: int) -> str:
    """«40 секунд» меньше минуты, дальше минуты с округлением вверх."""
    if seconds < 60:
        return _count(max(seconds, 1), "секунду", "секунды", "секунд")
    return _count(math.ceil(seconds / 60), "минуту", "минуты", "минут")


def _count(number: int, one: str, few: str, many: str) -> str:
    if number % 10 == 1 and number % 100 != 11:
        form = one
    elif 2 <= number % 10 <= 4 and not 12 <= number % 100 <= 14:
        form = few
    else:
        form = many
    return f"{number} {form}"


def _key(limit: Limit, subject: object) -> str:
    return f"{PREFIX}{limit.name}:{subject}"


def _skipped() -> None:
    logger.warning("лимит не проверен: Redis недоступен", extra={"stage": "rate_limit"})
