"""Очередь распознавания на Redis Streams (PRD §7.1).

Очередь хранит только ссылки на документы: источник истины о состоянии это PostgreSQL.
Поэтому потеря Redis не теряет документы: задача возврата в worker заново ставит в очередь
документы, которые зависли в статусе «загружен».

Имя `queue` занято стандартной библиотекой, поэтому модуль называется jobs.

Доставка «хотя бы один раз»: worker подтверждает сообщение (ack) после записи результата,
а неподтверждённые сообщения забирает другой потребитель (XAUTOCLAIM). Одно и то же
задание, доставленное дважды, безопасно: документ захватывается условным переходом статуса.
"""

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

import redis

from logging_setup import get_request_id

logger = logging.getLogger(__name__)

STREAM = "jobs:recognition"
GROUP = "recognition"
DELAYED = "jobs:delayed"

# Поток обрезается приблизительно до этой длины: подтверждённые сообщения иначе копились бы.
STREAM_MAX_LENGTH = 10_000

# За один проход планировщика переносится не больше заданий.
MOVE_BATCH = 100


@dataclass(frozen=True)
class Job:
    message_id: str
    document_id: int
    attempt: int
    request_id: str | None


def _payload(document_id: int, attempt: int) -> dict[str, str]:
    return {
        "document_id": str(document_id),
        "attempt": str(attempt),
        "request_id": get_request_id() or "",
    }


def _job(message_id: str, fields: dict[str, str]) -> Job:
    return Job(
        message_id=message_id,
        document_id=int(fields["document_id"]),
        attempt=int(fields.get("attempt", "1")),
        request_id=fields.get("request_id") or None,
    )


class JobQueue:
    def __init__(self, client: Any) -> None:
        self.client = client

    # --- постановка: не падает, если Redis недоступен ---

    def enqueue(self, document_id: int, attempt: int = 1) -> bool:
        """Ставит задание в поток. False, если Redis недоступен: документ остаётся в статусе
        «загружен», и его подберёт задача возврата (PRD §6.1)."""
        try:
            self._add(_payload(document_id, attempt))
        except redis.RedisError:
            logger.warning(
                "задание не поставлено в очередь",
                extra={"document_id": document_id, "stage": "enqueue"},
            )
            return False
        return True

    def schedule(
        self,
        document_id: int,
        attempt: int,
        delay_seconds: float,
        now: float | None = None,
    ) -> bool:
        """Откладывает задание: оно попадёт в поток, когда наступит время запуска."""
        due = (time.time() if now is None else now) + delay_seconds
        member = json.dumps(_payload(document_id, attempt), sort_keys=True)

        try:
            self.client.zadd(DELAYED, {member: due})
        except redis.RedisError:
            logger.warning(
                "отложенное задание не сохранено",
                extra={"document_id": document_id, "stage": "schedule"},
            )
            return False
        return True

    # --- работа worker: ошибки Redis поднимаются, цикл worker их переживает ---

    def ensure_group(self) -> None:
        """Группа читает поток с самого начала: задание, поставленное до её создания (например,
        после очистки Redis), не пропадает."""
        try:
            self.client.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        except redis.ResponseError as error:
            if "BUSYGROUP" not in str(error):
                raise

    def move_due(self, now: float | None = None) -> int:
        """Переносит созревшие отложенные задания в поток, возвращает их число.

        Сначала запись в поток, потом удаление из множества: сбой между ними даёт дубль
        задания, а не потерю, а дубль безвреден (второй захват документа не удастся)."""
        moment = time.time() if now is None else now
        due = self.client.zrangebyscore(
            DELAYED, "-inf", moment, start=0, num=MOVE_BATCH
        )
        moved = 0

        for member in due:
            text = member.decode() if isinstance(member, bytes) else member
            self._add(json.loads(text))
            if self.client.zrem(DELAYED, member):
                moved += 1

        return moved

    def read(self, consumer: str, count: int, block_ms: int | None = None) -> list[Job]:
        """Новые задания для потребителя. block_ms ждёт появления заданий (на настоящем Redis)."""

        def operation() -> Any:
            return self.client.xreadgroup(
                GROUP, consumer, {STREAM: ">"}, count=count, block=block_ms
            )

        response = self._with_group(operation)
        if not response:
            return []

        return [_job(message_id, fields) for message_id, fields in response[0][1]]

    def autoclaim(self, consumer: str, min_idle_ms: int, count: int) -> list[Job]:
        """Забирает задания, которые другой потребитель читал, но не подтвердил за min_idle_ms."""

        def operation() -> Any:
            return self.client.xautoclaim(
                STREAM,
                GROUP,
                consumer,
                min_idle_time=min_idle_ms,
                start_id="0-0",
                count=count,
            )

        response = self._with_group(operation)
        if not response:
            return []

        return [_job(message_id, fields) for message_id, fields in response[1]]

    def ack(self, message_id: str) -> None:
        self.client.xack(STREAM, GROUP, message_id)

    # --- внутреннее ---

    def _add(self, payload: dict[str, str]) -> None:
        self.client.xadd(STREAM, payload, maxlen=STREAM_MAX_LENGTH, approximate=True)

    def _with_group(self, operation: Any) -> Any:
        """Выполняет команду над группой; если группы нет (Redis очищен), создаёт её."""
        try:
            return operation()
        except redis.ResponseError as error:
            # Настоящий Redis отвечает NOGROUP, fakeredis (тесты без Docker) жалуется на ключ.
            message = str(error)
            if "NOGROUP" not in message and "requires the key to exist" not in message:
                raise
        self.ensure_group()
        return operation()
