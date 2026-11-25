"""Периодические задачи worker (PRD §6.3, §6.17, §7.1).

Каждая задача выполняется под advisory-блокировкой PostgreSQL (pg_try_advisory_xact_lock):
два экземпляра worker не делают одну работу одновременно, а второй просто пропускает запуск.
Задачи идемпотентны, поэтому лишний запуск тоже безвреден.
"""

import logging
import re
from datetime import UTC, datetime, timedelta

from db import (
    bump_stale_uploaded,
    delete_expired_refresh_tokens,
    delete_expired_telegram_codes,
    delete_old_updates,
    fetch_existing_document_ids,
    reset_stale_processing,
    try_task_lock,
)
from deps import job_queue, pool, storage

logger = logging.getLogger(__name__)

# Раз в 60 секунд (PRD §7.1).
REQUEUE_INTERVAL = 60.0
DAILY_INTERVAL = 24 * 60 * 60.0

# Документ «загружен» ждёт в очереди дольше этого, и его ставят в очередь заново.
UPLOADED_WAIT_MINUTES = 2
# Документ «распознаётся» без отметки активности дольше этого считается зависшим.
PROCESSING_SILENCE_MINUTES = 10

ORPHAN_AGE = timedelta(hours=24)
# Обработанные обновления бота хранятся столько дней: Telegram не повторяет их дольше суток.
TELEGRAM_UPDATES_DAYS = 7

# Номера advisory-блокировок задач (произвольные, но разные).
LOCK_REQUEUE = 730_001
LOCK_TOKENS = 730_002
LOCK_ORPHANS = 730_003
LOCK_LINK_CODES = 730_004
LOCK_UPDATES = 730_005

_OBJECT_KEY = re.compile(r"(\d+)/(\d+)/")
_ID_BATCH = 1000


def requeue_stale() -> int:
    """Возвращает зависшие документы в очередь. Возвращает число поставленных заданий.

    Так документы не теряются при потере данных Redis или падении обработчика: источник
    истины о документе это база, очередь лишь ссылки на неё."""
    with pool.connection() as conn:
        if not try_task_lock(conn, LOCK_REQUEUE):
            return 0
        reset = reset_stale_processing(conn, PROCESSING_SILENCE_MINUTES)
        waiting = bump_stale_uploaded(conn, UPLOADED_WAIT_MINUTES)

    # После коммита: worker должен увидеть уже возвращённые строки. Не вышло поставить
    # (Redis недоступен), документ ждёт следующего прохода через 2 минуты.
    for document_id in [*reset, *waiting]:
        job_queue.enqueue(document_id)

    if reset or waiting:
        logger.info(
            "документы возвращены в очередь",
            extra={"stage": "requeue"},
        )

    return len(reset) + len(waiting)


def delete_expired_tokens() -> int:
    with pool.connection() as conn:
        if not try_task_lock(conn, LOCK_TOKENS):
            return 0
        return delete_expired_refresh_tokens(conn)


def delete_expired_link_codes() -> int:
    with pool.connection() as conn:
        if not try_task_lock(conn, LOCK_LINK_CODES):
            return 0
        return delete_expired_telegram_codes(conn)


def delete_old_telegram_updates() -> int:
    with pool.connection() as conn:
        if not try_task_lock(conn, LOCK_UPDATES):
            return 0
        return delete_old_updates(conn, TELEGRAM_UPDATES_DAYS)


def delete_orphan_objects(now: datetime | None = None) -> int:
    """Удаляет из хранилища объекты, для которых нет документа и которым больше суток:
    остатки прерванных загрузок. Свежие не трогаем: документ мог ещё не попасть в базу.
    Объекты с чужими ключами (не <пользователь>/<документ>/…) не удаляются."""
    cutoff = (now or datetime.now(UTC)) - ORPHAN_AGE

    candidates: dict[int, list[str]] = {}
    for item in storage.iter_objects():
        match = _OBJECT_KEY.match(item.key)
        if match is not None and item.last_modified < cutoff:
            candidates.setdefault(int(match.group(2)), []).append(item.key)

    if not candidates:
        return 0

    with pool.connection() as conn:
        if not try_task_lock(conn, LOCK_ORPHANS):
            return 0

        ids = list(candidates)
        existing: set[int] = set()
        for start in range(0, len(ids), _ID_BATCH):
            existing |= fetch_existing_document_ids(
                conn, ids[start : start + _ID_BATCH]
            )

    orphans = [
        key
        for document_id, keys in candidates.items()
        if document_id not in existing
        for key in keys
    ]
    storage.delete_keys(orphans)

    if orphans:
        logger.info("удалены объекты без документа", extra={"stage": "cleanup"})

    return len(orphans)
