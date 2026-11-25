"""Ограничение частоты запросов (PRD §7.10): общее для API и бота.

Счётчики фиксированного окна лежат в Redis, ключ `rl:<лимит>:<субъект>`, окно отсчитывается
от первого действия. Место в лимите берётся заранее (`take`) и возвращается (`release`),
если действие не состоялось: вход прошёл, файл не принят. Так пачка одновременных запросов
не проскочит мимо счётчика. Без Redis лимиты не применяются, событие пишется в лог.
"""

import ipaddress
import logging
import math
from dataclasses import dataclass

import psycopg
import redis
from fastapi import Request

from config import TRUSTED_PROXIES
from db import count_documents_in_progress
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
# Принятые файлы пользователя из веба и Telegram вместе (intake.accept_file).
UPLOADS = Limit(
    "uploads", 100, 60 * 60, "Превышен лимит загрузок, повторите через {wait}"
)
# «Распознать заново», смена типа с новым разбором и массовое действие (одно нажатие).
REPROCESS = Limit("reprocess", 30, 60 * 60)
LINK_CODE = Limit("link_code", 10, 60 * 60)
# /start с недействительным кодом, на Telegram-аккаунт.
BAD_START = Limit("bad_start", 10, 60 * 60)

# Это не частота, а состояние: считается по базе и действует без Redis.
MAX_IN_PROGRESS = 200
IN_PROGRESS_RETRY = 60
IN_PROGRESS_TEXT = (
    "Слишком много документов в обработке. Дождитесь, пока распознаются уже "
    "отправленные"
)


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

    raise _refusal(limit, ttl_ms)


def check(limit: Limit, subject: object) -> None:
    """RateLimited, если окно уже заполнено. Ничего не расходует."""
    key = _key(limit, subject)
    try:
        pipe = job_queue.client.pipeline()
        pipe.get(key)
        pipe.pttl(key)
        used, ttl_ms = pipe.execute()
    except redis.RedisError:
        _skipped()
        return

    if used is not None and int(used) >= limit.max:
        raise _refusal(limit, ttl_ms)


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


def room_left(
    conn: psycopg.Connection, user_id: int, excluding: int | None = None
) -> int:
    """Сколько ещё документов пользователя можно отправить на распознавание."""
    busy = count_documents_in_progress(conn, user_id, excluding)
    return max(MAX_IN_PROGRESS - busy, 0)


def ensure_room(
    conn: psycopg.Connection, user_id: int, excluding: int | None = None
) -> None:
    """RateLimited, если в обработке уже 200 документов. Проверка не атомарна: несколько
    одновременных приёмов одного пользователя могут превысить предел на пару документов."""
    if not room_left(conn, user_id, excluding):
        raise RateLimited(IN_PROGRESS_TEXT, IN_PROGRESS_RETRY)


def client_ip(request: Request) -> str:
    """Адрес клиента из соединения. X-Forwarded-For учитывается, только если соединение
    пришло от доверенного прокси (TRUSTED_PROXIES): тогда это крайний справа посторонний
    адрес заголовка, то есть тот, который записал сам прокси. Всё левее клиент мог
    приписать сам."""
    host = request.client.host if request.client else "unknown"
    if not _is_trusted(host):
        return host

    forwarded = [
        part.strip()
        for value in request.headers.getlist("x-forwarded-for")
        for part in value.split(",")
    ]
    nearest = host
    for address in reversed(forwarded):
        if _parse_address(address) is None:
            break
        nearest = address
        if not _is_trusted(address):
            break
    return nearest


def _parse_address(
    value: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    # ::ffff:10.0.0.1 это тот же 10.0.0.1.
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _is_trusted(value: str) -> bool:
    address = _parse_address(value)
    return address is not None and any(
        address in network for network in TRUSTED_PROXIES
    )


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


def _refusal(limit: Limit, ttl_ms: int) -> RateLimited:
    retry_after = max(math.ceil(ttl_ms / 1000), 1)
    return RateLimited(limit.message.format(wait=wait_text(retry_after)), retry_after)


def _key(limit: Limit, subject: object) -> str:
    return f"{PREFIX}{limit.name}:{subject}"


def _skipped() -> None:
    logger.warning("лимит не проверен: Redis недоступен", extra={"stage": "rate_limit"})
